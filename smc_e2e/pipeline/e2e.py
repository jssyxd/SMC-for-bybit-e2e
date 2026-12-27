"""Deterministic end-to-end pipeline for SMC v4 on Bybit (BTC/ETH/BNB).

Stages (mapped to the RD-Agent tutorial chapter-4 pipeline):
  audit data -> causal feature panel -> factor IC screen -> candidate signals
  -> triple-barrier net-R labels -> rolling walk-forward folds (purge + label
  maturity) -> LightGBM meta-label per fold (threshold on validation only)
  -> continuous OOS backtest B0 (frozen SMC v4) vs B1 (model-gated)
  -> metrics / gates / attribution -> immutable model registry / report.

No LLM is called inside the loop.  Test folds are never used for feature
scaling, threshold selection or model fitting.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..backtest.metrics import attribution, gate_verdict, round_metrics
from ..backtest.simulator import MarketData, SMCv4Backtester
from ..config import E2EConfig, config_hash, config_to_dict, default_config, validate_config
from ..data.bybit import (
    audit_universe,
    load_funding,
    load_universe_bars,
)
from ..evaluation.walkforward import (
    add_months_ms,
    fold_for_ts,
    fold_summary,
    generate_folds,
    matured_mask,
    parse_date_ms,
)
from ..features.factor_eval import compute_factor_ic
from ..features.panel import (
    build_candidate_matrix,
    build_panel,
    feature_names_for,
    panel_manifest,
)
from ..features.smc import build_candidates, compute_smc_features
from ..evaluation.overfitting import deflated_sharpe_ratio, pbo_cscv
from ..gate_tuning import gate_mask, select_gate_params
from ..selection_validation import (
    monthly_slice_metrics,
    select_gate_monthly,
    window_definitions,
)
from ..governance import (
    GovernanceViolation,
    assert_research_window,
    research_cutoff_ms,
    verify_run,
    verify_spec,
    write_experiment_spec,
)
from ..labels.triple_barrier import build_trade_labels
from ..models.meta_label import predict_proba, save_bundle, train_meta_label
from ..models.registry import ImmutableRegistry, write_manifest

__all__ = ["run_e2e", "run_baseline_backtest", "prepare_panel", "load_execution_data"]


def _jsonable(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        v = float(obj)
        return v if np.isfinite(v) else None
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, float) and not np.isfinite(obj):
        return None
    return obj


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(_jsonable(obj), indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8")


def _iso(ts_ms: int | None) -> str | None:
    if ts_ms is None:
        return None
    return datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=timezone.utc).isoformat()


def load_execution_data(cfg: E2EConfig) -> tuple[dict[str, pd.DataFrame] | None, dict[str, pd.DataFrame] | None]:
    """Load research 1m OHLCV + 1m mark staging when execution_timeframe=1m."""
    if str(getattr(cfg.data, "execution_timeframe", "15m")) != "1m":
        return None, None
    cutoff = research_cutoff_ms()
    start_ms = parse_date_ms(cfg.walkforward.start)
    end_ms = parse_date_ms(cfg.walkforward.end)
    exec_bars: dict[str, pd.DataFrame] = {}
    mark_bars: dict[str, pd.DataFrame] = {}
    for sym in cfg.universe.symbols:
        p1 = Path(cfg.data.execution_root) / sym / "1m" / f"{sym}_1m.parquet"
        pm = Path(cfg.data.mark_root) / sym / "1m" / f"{sym}_mark_1m.parquet"
        if not p1.exists():
            raise FileNotFoundError(f"1m execution data missing for {sym}: {p1}")
        if not pm.exists():
            raise FileNotFoundError(f"1m mark data missing for {sym}: {pm}")
        df = pd.read_parquet(p1)
        df["timestamp"] = df["timestamp"].astype("int64")
        df["close_ms"] = df["timestamp"] + 60_000
        df = df.loc[df["close_ms"] <= cutoff].sort_values("close_ms").reset_index(drop=True)
        if len(df) == 0:
            raise GovernanceViolation(f"1m execution data for {sym} empty after holdout trim")
        if int(df["close_ms"].iloc[0]) > start_ms + 15 * 60_000 or int(df["close_ms"].iloc[-1]) < end_ms:
            raise ValueError(
                f"1m execution data for {sym} does not cover research window "
                f"{df['close_ms'].iloc[0]}..{df['close_ms'].iloc[-1]} vs {start_ms}..{end_ms}"
            )
        exec_bars[sym] = df[["timestamp", "close_ms", "open", "high", "low", "close", "volume"]]
        mdf = pd.read_parquet(pm)
        mdf["timestamp"] = mdf["timestamp"].astype("int64")
        mdf["close_ms"] = mdf["timestamp"] + 60_000
        mdf = mdf.loc[mdf["close_ms"] <= cutoff].sort_values("close_ms").reset_index(drop=True)
        if len(mdf) == 0:
            raise GovernanceViolation(f"1m mark data for {sym} empty after holdout trim")
        mark_bars[sym] = mdf[["timestamp", "close_ms", "close"]]
    return exec_bars, mark_bars


def prepare_panel(cfg: E2EConfig):
    """Load Bybit bars + funding and build SMC features + causal panel.

    Research inputs are hard-trimmed at the protected holdout start so a
    refreshed lake cannot leak sealed holdout data into features/labels.  A run
    whose audited source files extend into holdout is still rejected by the
    independent Gatekeeper (``data_before_holdout``).
    """
    cutoff = research_cutoff_ms()
    raw_bars = load_universe_bars(cfg)
    bars_15m = {}
    for s, df in raw_bars.items():
        trimmed = df.loc[df["close_ms"].astype("int64") <= cutoff].reset_index(drop=True)
        if len(trimmed) == 0:
            raise GovernanceViolation(f"research bars for {s} end before holdout cutoff {cutoff}")
        bars_15m[s] = trimmed
    funding = {}
    for s in cfg.universe.symbols:
        f = load_funding(s, cfg.data.funding_root)
        funding[s] = f.loc[f["ts_event"].astype("int64") < cutoff].reset_index(drop=True)
    smc_features = {s: compute_smc_features(bars_15m[s], cfg.strategy) for s in cfg.universe.symbols}
    panel = build_panel(smc_features, funding, cfg)
    return bars_15m, funding, smc_features, panel


def _annotate_funding_complete(
    rounds: list[dict],
    funding: dict[str, pd.DataFrame],
    cfg: E2EConfig,
) -> None:
    if not cfg.costs.include_funding:
        for r in rounds:
            r.setdefault("funding_complete", True)
        return
    default_step = int(cfg.costs.funding_interval_hours) * 3600 * 1000
    for r in rounds:
        sym = r["symbol"]
        f = funding.get(sym)
        entry = int(r["entry_ts_ms"])
        exit_ = int(r["exit_ts_ms"])
        step = default_step
        if f is not None and len(f):
            if "funding_interval_hours" in f.columns:
                vals = pd.to_numeric(f["funding_interval_hours"], errors="coerce").dropna()
                if len(vals) and float(vals.median()) > 0:
                    step = int(round(float(vals.median()))) * 3600 * 1000
            elif len(f) > 1:
                diffs = np.diff(f["ts_event"].to_numpy(dtype=np.int64))
                pos = diffs[diffs > 0]
                if len(pos):
                    step = int(np.median(pos))
        # holding window [entry_close_ms, exit_close_ms)
        expected = max(0, int((exit_ - 1) // step) - int((entry - 1) // step)) if step > 0 and exit_ > entry else 0
        actual = 0
        if f is not None and len(f):
            ts = f["ts_event"].to_numpy(dtype=np.int64)
            lo = int(np.searchsorted(ts, entry, side="left"))
            hi = int(np.searchsorted(ts, exit_, side="left"))
            actual = max(0, hi - lo)
        r["funding_complete"] = bool(f is not None and len(f) and actual >= expected)


def _annotate_fold(rounds: list[dict], folds: list[Any]) -> None:
    for r in rounds:
        fid = fold_for_ts(folds, int(r.get("entry_ts_ms", r.get("signal_ts_ms", 0))))
        if fid < 0:
            fid = fold_for_ts(folds, int(r.get("signal_ts_ms", 0)))
        r["fold"] = int(fid)


def _rounds_to_df(rounds: list[dict]) -> pd.DataFrame:
    cols = [
        "fold", "symbol", "direction", "signal_ts_ms", "entry_ts_ms", "exit_ts_ms",
        "entry_px", "qty_total", "sl", "tp1", "tp2", "sl_dist", "atr_signal",
        "score", "u", "c", "gross_pnl", "fees", "funding", "net_pnl", "r_net",
        "win", "outcome", "legs", "holding_bars", "params_hash", "boundary_close",
        "funding_complete",
    ]
    if not rounds:
        return pd.DataFrame(columns=cols)
    rows = []
    for r in rounds:
        rows.append({c: r.get(c) for c in cols})
    return pd.DataFrame(rows, columns=cols)


def _fmt_table(rows: list[list[Any]]) -> str:
    if not rows:
        return ""
    header = rows[0]
    sep = ["---"] * len(header)
    lines = ["| " + " | ".join(str(x) for x in header) + " |",
             "| " + " | ".join(sep) + " |"]
    for r in rows[1:]:
        lines.append("| " + " | ".join(str(x) for x in r) + " |")
    return "\n".join(lines)


def _write_report(
    path: Path,
    cfg: E2EConfig,
    summary: dict[str, Any],
) -> None:
    b0 = summary.get("b0", {})
    b1 = summary.get("b1", {})
    m0 = b0.get("metrics", {})
    m1 = b1.get("metrics", {}) if b1 else {}
    lines: list[str] = []
    lines.append("# SMC v4 → Bybit E2E run report")
    lines.append("")
    lines.append(f"- generated (UTC): {summary['run_meta']['generated_utc']}")
    lines.append(f"- config: `{cfg.name}` v{cfg.version}, baseline `{cfg.strategy.baseline_id}`, "
                 f"hash `{summary['run_meta']['config_hash'][:16]}`")
    lines.append(f"- universe: {', '.join(cfg.universe.symbols)} on {cfg.universe.venue} {cfg.universe.product} ({cfg.universe.timeframe})")
    lines.append(f"- data audit: {'PASS' if summary['data_audit']['ok'] else 'FAIL'} "
                 f"({len(summary['data_audit']['errors'])} errors)")
    lines.append("")
    lines.append("## Pipeline stages (tutorial ch.4 mapping)")
    lines.append("")
    lines.append("data audit → causal SMC/panel features → factor IC screen → candidate signals → "
                 "triple-barrier net-R labels → walk-forward train/validation/test (purge + label maturity) → "
                 "LightGBM meta-label → deterministic backtest B0/B1 → gates → registry/report")
    lines.append("")
    cs = summary.get("candidate_stats", {})
    lines.append("## Data & labels")
    lines.append("")
    lines.append(f"- candidate envelope: {cs.get('n_candidates', 0)} "
                 f"(default-gate {cs.get('n_gate_passed_default', 0)}, filled {cs.get('n_filled', 0)}, "
                 f"valid {cs.get('n_valid', 0)}, win rate {cs.get('win_rate', 0.0):.4f}, "
                 f"mean net_r {cs.get('mean_net_r', 0.0):.4f})")
    lines.append(f"- feature count: {summary['panel']['n_features']}; "
                 f"factor IC rows: {summary.get('n_factors', 0)}")
    lines.append("")
    lines.append("## Walk-forward folds")
    lines.append("")
    fold_rows = [["fold", "val→test", "gate(u_max,c_max)", "train_n", "val_n", "test_cand", "val_trades", "threshold", "val_EV_R"]]
    for f in summary.get("folds", []):
        gate_txt = (f"({f.get('gate_u_max')},{f.get('gate_c_max')})"
                    if f.get("gate_u_max") is not None else "n/a")
        fold_rows.append([
            f.get("index"), f.get("label"), gate_txt, f.get("n_train", 0), f.get("n_val", 0),
            f.get("n_test_candidates", 0), f.get("val_trades"), f.get("threshold"),
            f"{f.get('val_net_expectancy', 0.0):.4f}" if f.get("threshold") is not None else "n/a",
        ])
    lines.append(_fmt_table(fold_rows))
    lines.append("")
    if b1:
        lines.append("## OOS backtest comparison (continuous test span)")
        lines.append("")
        rows = [["metric", "B0 frozen SMC v4", "B1 LightGBM meta-label"]]
        keys = [
            ("trades", "trades"), ("win_rate", "win_rate"), ("gross_pnl", "gross_pnl"),
            ("fees", "fees"), ("funding", "funding"), ("net_pnl", "net_pnl"),
            ("net_expectancy", "net_expectancy"), ("bootstrap_net_lcb", "bootstrap_net_lcb"),
            ("profit_factor", "profit_factor"), ("max_drawdown_pct", "max_drawdown_pct"),
            ("sharpe", "sharpe"), ("avg_r", "avg_r"),
        ]
        for label, key in keys:
            v0 = m0.get(key, 0.0)
            v1 = m1.get(key, 0.0)
            if isinstance(v0, float):
                rows.append([label, f"{v0:.4f}", f"{v1:.4f}"])
            else:
                rows.append([label, v0, v1])
        lines.append(_fmt_table(rows))
        lines.append("")
        lines.append("### Gates")
        lines.append("")
        g1 = b1.get("verdict", {})
        lines.append(f"- B1 verdict: **{'PASS' if g1.get('pass') else 'REJECT'}**")
        lines.append(f"- failed checks: {g1.get('failed_checks', [])}")
        for name, det in g1.get("details", {}).items():
            lines.append(f"  - `{name}`: value={det.get('value')} threshold={det.get('threshold')}")
        lines.append("")
    else:
        lines.append("## OOS backtest (B0 only; model disabled/skipped)")
        lines.append("")
        rows = [["metric", "B0 frozen SMC v4"]]
        for key in ["trades", "win_rate", "gross_pnl", "fees", "funding", "net_pnl",
                    "net_expectancy", "bootstrap_net_lcb", "profit_factor",
                    "max_drawdown_pct", "sharpe"]:
            v = m0.get(key, 0.0)
            rows.append([key, f"{v:.4f}" if isinstance(v, float) else v])
        lines.append(_fmt_table(rows))
        lines.append("")
    # attribution
    for name, blk in (("B0", b0), ("B1", b1)):
        if not blk:
            continue
        att = blk.get("attribution", {})
        lines.append(f"### {name} attribution by symbol")
        lines.append("")
        arows = [["symbol", "trades", "win_rate", "net_pnl", "net_expectancy"]]
        for sym, v in att.get("by_symbol", {}).items():
            arows.append([sym, v.get("trades"), f"{v.get('win_rate', 0.0):.4f}",
                          f"{v.get('net_pnl', 0.0):.2f}", f"{v.get('net_expectancy', 0.0):.4f}"])
        lines.append(_fmt_table(arows))
        lines.append("")
        lines.append(f"### {name} attribution by exit reason")
        lines.append("")
        erows = [["exit_reason", "trades", "win_rate", "net_pnl"]]
        for k, v in att.get("by_exit_reason", {}).items():
            erows.append([k, v.get("trades"), f"{v.get('win_rate', 0.0):.4f}", f"{v.get('net_pnl', 0.0):.2f}"])
        lines.append(_fmt_table(erows))
        lines.append("")
    lines.append("## Honest caveats")
    lines.append("")
    lines.append("- Bybit lake is OHLCV-only (15m/30m/1h/4h) + 8h funding; no L2/order-flow/ticks. "
                 "Intrabar path is conservative (stop-loss first when SL/TP touch the same bar).")
    lines.append("- Entry is a resting limit at close -/+ 0.20*ATR valid t+1..t+3; V5 exits: TP1 1.5R limit "
                 "(maker, 30%), TP2 2.0R market (taker, remaining 70%), SL market (taker), TP1 fallback "
                 "(taker at TP1 on first pullback after trading beyond TP1 without TP2); original SL stays "
                 "in place after TP1 (no breakeven move). Bybit maker 2.0 bps / taker 5.5 bps; funding is "
                 "charged on open positions at every settlement in [entry_close_ms, exit_close_ms) (long "
                 "pays positive rates).")
    lines.append("- Training/validation labels must mature before boundary - (purge + embargo) bars; "
                 "test fold data is never used for fitting or threshold selection. A fold with "
                 "insufficient validation trades abstains (no model-gated signals).")
    lines.append(f"- Execution path: {cfg.data.execution_timeframe}; 1m mode uses 1m OHLCV + 1m mark "
                 "staging from the research backfill (never holdout); funding settlements use real "
                 "ts_event cadence per symbol.")
    lines.append(f"- baseline_id={cfg.strategy.baseline_id} is provenance only; u_max/c_max are non-frozen "
                 "and re-selected per fold from the training window (matured labels, grid search; test never "
                 "used). Selection validation is monthly nested IS/OOS with lookback windows T-2..T-32 "
                 "(weight 1.0), T-33..T-93 (0.5), T-2..T-730 (0.2; additive overlap); labels must mature "
                 f"before T-{int(cfg.selection_validation.exclude_recent_days)} days. The last fold may be "
                 "partial when walkforward.end clamps it.")
    lines.append(f"- execution timeframe: `{cfg.data.execution_timeframe}` (signal/features 15m); "
                 "labels/simulator/backtest use the configured execution bars; 1m mode uses 1m mark "
                 "close for funding. NautilusTrader v2 parity is verified separately "
                 "(`reports/nautilus_v2_preflight.json`, `reports/nautilus_v5_parity.json`). "
                 "Open positions at the end of the test span are force-closed as END_OF_WINDOW.")
    lines.append("- Threshold selection is on each fold's validation window only; test folds are never used for fitting.")
    sv_sum = summary.get("selection_validation") or {}
    if sv_sum.get("enabled"):
        lines.append("")
        lines.append("## Monthly nested selection validation (u_max/c_max)")
        lines.append("")
        lines.append(f"- method: `{sv_sum.get('method')}`; folds={sv_sum.get('n_folds')}, "
                     f"selected={sv_sum.get('n_selected')}, fallback={sv_sum.get('n_fallback')}; "
                     f"exclude recent days={sv_sum.get('exclude_recent_days')}, IS day<={sv_sum.get('is_end_day')}")
        lines.append("- windows: " + ", ".join(
            f"{w['name']} [T-{w['start_days']}d,T-{w['end_days']}d) w={w['weight']}"
            for w in sv_sum.get("windows", [])
        ) + " (additive on overlap)")
        gd = sv_sum.get("aggregate_nested_dsr") or {}
        gp = sv_sum.get("aggregate_nested_pbo") or {}
        lines.append(f"- aggregate nested DSR: {gd.get('dsr')} (observed SR {gd.get('observed_sharpe')}, "
                     f"benchmark {gd.get('benchmark_sharpe')}, n_trials={gd.get('n_trials')}, "
                     f"n_periods={gd.get('n_periods')})")
        lines.append(f"- aggregate nested PBO: {gp.get('pbo')} (splits={gp.get('n_splits')}, "
                     f"blocks={gp.get('n_blocks')}, n_trials={gp.get('n_trials')}, "
                     f"median OOS rank={gp.get('median_oos_rank')})")
        gd_o = sv_sum.get("aggregate_outer_dsr") or {}
        gp_o = sv_sum.get("aggregate_outer_pbo") or {}
        lines.append(f"- aggregate outer-test monthly DSR: {gd_o.get('dsr')} "
                     f"(observed SR {gd_o.get('observed_sharpe')}, benchmark {gd_o.get('benchmark_sharpe')}, "
                     f"n_trials={gd_o.get('n_trials')}, n_periods={gd_o.get('n_periods')})")
        lines.append(f"- aggregate outer-test monthly PBO: {gp_o.get('pbo')} "
                     f"(splits={gp_o.get('n_splits')}, blocks={gp_o.get('n_blocks')}, "
                     f"n_trials={gp_o.get('n_trials')}, median OOS rank={gp_o.get('median_oos_rank')})")
        lines.append("")
        lines.append("### Monthly slice secondary validation (net PnL / win rate / max DD)")
        lines.append("")
        ms = summary.get("monthly_slices") or {}
        m_rows = [["slice_month", "B0 trades", "B0 net PnL", "B0 win", "B0 maxDD%",
                   "B1 trades", "B1 net PnL", "B1 win", "B1 maxDD%"]]
        b0_slices = (ms.get("b0") or {}).get("slices", [])
        b1_slices = (ms.get("b1") or {}).get("slices", []) if ms.get("b1") else []
        b1_map = {r["slice_month"]: r for r in b1_slices}
        for r in b0_slices:
            b1r = b1_map.get(r["slice_month"], {})
            m_rows.append([
                r["slice_month"],
                r["trades"], f"{r['net_pnl']:.2f}", f"{r['win_rate']:.4f}", f"{r['max_drawdown_pct']*100:.2f}",
                b1r.get("trades", ""), f"{b1r.get('net_pnl', 0.0):.2f}" if b1r else "",
                f"{b1r.get('win_rate', 0.0):.4f}" if b1r else "",
                f"{b1r.get('max_drawdown_pct', 0.0)*100:.2f}" if b1r else "",
            ])
        lines.append(_fmt_table(m_rows))
        for arm in ("b0", "b1"):
            ms_arm = ms.get(arm)
            if ms_arm and ms_arm.get("summary"):
                s = ms_arm["summary"]
                lines.append(f"- {arm.upper()} monthly summary: active={s.get('active_months')}/"
                             f"{s.get('months')}, positive={s.get('positive_months')} "
                             f"({s.get('positive_month_ratio', 0.0):.4f}), net_sum={s.get('net_pnl_sum', 0.0):.2f}, "
                             f"worst={s.get('worst_month')}:{s.get('worst_month_net_pnl', 0.0):.2f}, "
                             f"best={s.get('best_month')}:{s.get('best_month_net_pnl', 0.0):.2f}, "
                             f"overall maxDD%={s.get('overall_max_drawdown_pct', 0.0)*100:.2f}")
    lines.append("- Signal direction comes from the frozen SMC v4 rule; the LightGBM meta-label only gates entries.")
    lines.append("- Results are research-only; a PASS verdict is not a promotion decision (manual activation only).")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_baseline_backtest(
    cfg: E2EConfig | None = None,
    start: str | None = None,
    end: str | None = None,
) -> dict[str, Any]:
    """Run the frozen SMC v4 rule baseline (B0) over ``[start, end)``."""
    cfg = cfg or default_config()
    validate_config(cfg)
    start_ms = parse_date_ms(start or cfg.walkforward.start)
    end_ms = parse_date_ms(end or cfg.walkforward.end)
    assert_research_window(start_ms, end_ms)
    bars, funding, smc, panel = prepare_panel(cfg)
    exec_bars, mark_bars = load_execution_data(cfg)
    market = MarketData.from_panels(
        panel, list(cfg.universe.symbols), funding,
        exec_bars_by_symbol=exec_bars, mark_by_symbol=mark_bars,
    )
    bt = SMCv4Backtester(market, cfg)
    res = bt.run(start_ms, end_ms, signal_fn=None)
    _annotate_funding_complete(res["rounds"], funding, cfg)
    metrics = round_metrics(res["rounds"], initial_equity=cfg.risk.initial_equity)
    return {
        "start_ms": start_ms,
        "end_ms": end_ms,
        "metrics": metrics,
        "rounds": res["rounds"],
        "signals": res["signals"],
        "halted": res["halted"],
        "risk_state": res["risk_state"],
        "config_hash": config_hash(cfg),
    }


def run_e2e(
    cfg: E2EConfig | None = None,
    out_dir: str | Path | None = None,
    max_folds: int | None = None,
    skip_model: bool = False,
) -> dict[str, Any]:
    """Run the full deterministic E2E cycle and write artifacts under ``out_dir``."""
    t0 = time.time()
    cfg = cfg or default_config()
    validate_config(cfg)
    out = Path(out_dir or "reports/e2e/run")
    out.mkdir(parents=True, exist_ok=True)
    (out / "models").mkdir(parents=True, exist_ok=True)
    registry = ImmutableRegistry(out / "registry")
    # 0) independent Gatekeeper preflight: ExperimentSpec + protected policy + holdout boundary
    spec_path = write_experiment_spec(cfg, out)
    verify_spec(spec_path)

    # 1) data audit (fail-closed)
    audit = audit_universe(cfg)
    _write_json(out / "data_audit.json", audit)
    if not audit.get("ok"):
        raise RuntimeError(f"Bybit data audit failed: {audit.get('errors')}")

    # 2) load + panel + factor screen
    bars_15m, funding, smc_features, panel = prepare_panel(cfg)
    exec_bars, mark_bars = load_execution_data(cfg)
    chash = config_hash(cfg)
    pman = panel_manifest(panel, cfg, chash)
    _write_json(out / "panel_manifest.json", pman)
    factor_ic = compute_factor_ic(panel, list(feature_names_for(cfg)), horizon_bars=16, cfg=cfg)
    factor_ic.to_csv(out / "factor_ic.csv", index=False)

    # 3) candidates + triple-barrier net-R labels
    candidates = build_candidates(smc_features, cfg)
    labeled = build_trade_labels(
        smc_features, candidates, funding, cfg,
        exec_bars_by_symbol=exec_bars, mark_by_symbol=mark_bars,
    )
    matrix, fnames = build_candidate_matrix(panel, labeled, cfg)
    filled = matrix["filled"].astype(bool).to_numpy() if len(matrix) else np.zeros(0, dtype=bool)
    valid = matrix["valid"].astype(bool).to_numpy() if len(matrix) else np.zeros(0, dtype=bool)
    filled_valid = filled & valid
    gate_default = (
        matrix["gate_passed"].astype(bool).to_numpy()
        if len(matrix) and "gate_passed" in matrix.columns
        else np.ones(len(matrix), dtype=bool)
    )
    default_fv = filled_valid & gate_default
    candidate_stats = {
        "n_candidates": int(len(matrix)),
        "n_gate_passed_default": int(gate_default.sum()) if len(matrix) else 0,
        "n_filled": int(filled.sum()),
        "n_valid": int(valid.sum()),
        "n_filled_valid": int(filled_valid.sum()),
        "n_default_gate_filled_valid": int(default_fv.sum()),
        "n_funding_incomplete": int((~matrix["funding_complete"].astype(bool)).sum()) if len(matrix) and "funding_complete" in matrix.columns else 0,
        "n_features_incomplete": int((~matrix["features_complete"].astype(bool)).sum()) if len(matrix) and "features_complete" in matrix.columns else 0,
        "win_rate": float(matrix.loc[filled_valid, "win"].astype(float).mean()) if filled_valid.any() else 0.0,
        "mean_net_r": float(matrix.loc[filled_valid, "net_r"].astype(float).mean()) if filled_valid.any() else 0.0,
        "default_gate_win_rate": float(matrix.loc[default_fv, "win"].astype(float).mean()) if default_fv.any() else 0.0,
        "default_gate_mean_net_r": float(matrix.loc[default_fv, "net_r"].astype(float).mean()) if default_fv.any() else 0.0,
        "by_symbol": {
            s: int((matrix["symbol"] == s).sum()) if len(matrix) else 0
            for s in cfg.universe.symbols
        },
    }
    _write_json(out / "candidate_summary.json", candidate_stats)

    # 4) folds
    folds = generate_folds(cfg.walkforward)
    limit = int(max_folds) if max_folds is not None else int(cfg.walkforward.max_folds or 0)
    if limit > 0:
        folds = folds[:limit]
    if not folds:
        raise RuntimeError("no walk-forward folds generated; check walkforward.start/end")

    # label maturity cutoff uses purge + embargo bars on every boundary
    gap_bars = int(cfg.walkforward.purge_bars) + int(cfg.walkforward.embargo_bars)
    model_enabled = bool(cfg.model.enabled) and not bool(skip_model)
    fold_records: list[dict[str, Any]] = []
    gate_by_fold: dict[int, tuple[float, float]] = {}
    gate_rows_all: list[dict[str, Any]] = []
    selection_folds: list[dict[str, Any]] = []
    selection_trial_rows: list[dict[str, Any]] = []
    selection_outer_trial_rows: list[dict[str, Any]] = []
    sv_enabled = bool(cfg.selection_validation.enabled) and bool(cfg.gate_tuning.enabled)
    sig_map: dict[tuple[str, int], tuple[int, float, float, float]] = {}
    staged_root = out / "models" / "_stage"
    staged_root.mkdir(parents=True, exist_ok=True)

    for fold in folds:
        full_test_end = add_months_ms(fold.test_start_ms, int(cfg.walkforward.test_months))
        rec: dict[str, Any] = {
            "index": int(fold.index),
            "label": fold.label,
            "partial": bool(fold.test_end_ms < full_test_end),
            "train_start_utc": _iso(fold.train_start_ms),
            "train_end_utc": _iso(fold.train_end_ms),
            "val_start_utc": _iso(fold.val_start_ms),
            "val_end_utc": _iso(fold.val_end_ms),
            "test_start_utc": _iso(fold.test_start_ms),
            "test_end_utc": _iso(fold.test_end_ms),
            "status": "ok",
            "threshold": None,
            "val_trades": 0,
            "val_net_expectancy": 0.0,
            "n_train": 0,
            "n_val": 0,
            "n_test_candidates": 0,
            "gate_u_max": None,
            "gate_c_max": None,
            "gate_selection_reason": None,
            "gate_selection_mode": None,
            "gate_selection_trades": 0,
            "gate_selection_objective": None,
            "gate_selection_is_trades": 0,
            "gate_selection_oos_trades": 0,
            "gate_nested_oos": None,
            "gate_dsr": None,
            "gate_pbo": None,
            "gate_window3_full_coverage": None,
        }
        if len(matrix) == 0:
            rec["status"] = "no_candidates"
            fold_records.append(rec)
            continue
        ts = matrix["ts_ms"].to_numpy(dtype=np.int64)
        filled_arr = filled
        valid_arr = valid
        feat_ok = (
            matrix["features_complete"].astype(bool).to_numpy()
            if "features_complete" in matrix.columns else np.ones(len(matrix), dtype=bool)
        )
        funding_ok = (
            matrix["funding_complete"].astype(bool).to_numpy()
            if ("funding_complete" in matrix.columns and cfg.costs.include_funding)
            else np.ones(len(matrix), dtype=bool)
        )
        mature_train = matured_mask(matrix, fold.train_end_ms, gap_bars)
        mature_val = matured_mask(matrix, fold.val_end_ms, gap_bars)
        base_ok = filled_arr & valid_arr & feat_ok & funding_ok
        train_window_mask = (
            base_ok & mature_train
            & (ts >= fold.train_start_ms) & (ts < fold.train_end_ms)
        )
        val_window_mask = (
            base_ok & mature_val
            & (ts >= fold.val_start_ms) & (ts < fold.val_end_ms)
        )
        # u_max / c_max are non-frozen: choose them on the selection window only
        # (train by default; validation optional; never test).
        if cfg.gate_tuning.enabled:
            if sv_enabled:
                sel = select_gate_monthly(
                    matrix, cfg, int(fold.test_start_ms),
                    fold_index=int(fold.index), base_mask=base_ok,
                )
                rec["gate_selection_mode"] = "monthly_nested_is_oos"
                rec["gate_selection_is_trades"] = int(sel.get("trades", 0))
                rec["gate_selection_oos_trades"] = int((sel.get("nested_oos") or {}).get("trades", 0))
                rec["gate_nested_oos"] = sel.get("nested_oos")
                rec["gate_dsr"] = (sel.get("dsr") or {}).get("dsr") if isinstance(sel.get("dsr"), dict) else None
                rec["gate_pbo"] = (sel.get("pbo") or {}).get("pbo") if isinstance(sel.get("pbo"), dict) else None
                ws = sel.get("window_stats") or {}
                rec["gate_window3_full_coverage"] = bool(ws.get("window3_full_coverage"))
                sel_summary = {k: v for k, v in sel.items() if k not in ("grid_rows", "nested_trial_means")}
                selection_folds.append(sel_summary)
                if sel.get("nested_trial_means"):
                    selection_trial_rows.append({
                        "fold": int(fold.index),
                        "slice_month": str(fold.label).split("..")[0],
                        "trial_means": list(sel.get("nested_trial_means") or []),
                    })
            else:
                sel_mask = train_window_mask if cfg.gate_tuning.selection_split == "train" else val_window_mask
                sel = select_gate_params(
                    matrix.loc[sel_mask].reset_index(drop=True), cfg, fold_index=fold.index,
                )
                rec["gate_selection_mode"] = "legacy_train_window"
            gate_u = float(sel["u_max"])
            gate_c = float(sel["c_max"])
            gate_rows_all.extend(sel.get("grid_rows", []))
            gate_by_fold[int(fold.index)] = (gate_u, gate_c)
            rec["gate_u_max"] = gate_u
            rec["gate_c_max"] = gate_c
            rec["gate_selection_reason"] = sel.get("reason")
            rec["gate_selection_trades"] = int(sel.get("trades", 0))
            rec["gate_selection_objective"] = sel.get("objective")
        else:
            gate_u = float(cfg.strategy.u_max)
            gate_c = float(cfg.strategy.c_max)
            rec["gate_u_max"] = gate_u
            rec["gate_c_max"] = gate_c
            rec["gate_selection_reason"] = "disabled"
            rec["gate_selection_mode"] = "disabled"
        selected_gate = gate_mask(matrix, gate_u, gate_c)
        train_mask = train_window_mask & selected_gate
        val_mask = val_window_mask & selected_gate
        test_mask = (
            (ts >= fold.test_start_ms) & (ts < fold.test_end_ms) & feat_ok & selected_gate
        )
        if sv_enabled:
            # Post-selection diagnostic matrix: each grid trial's mean net_r on
            # the outer test month (never used for selection).  Missing months
            # / no-trade trials are 0 so rows/columns stay aligned.
            test_base = base_ok & (ts >= fold.test_start_ms) & (ts < fold.test_end_ms)
            netr_all = matrix["net_r"].to_numpy(dtype=float) if len(matrix) else np.zeros(0)
            u_all = pd.to_numeric(matrix["u"], errors="coerce").to_numpy(dtype=float) if len(matrix) else np.zeros(0)
            c_all = pd.to_numeric(matrix["c"], errors="coerce").to_numpy(dtype=float) if len(matrix) else np.zeros(0)
            finite_r = np.isfinite(netr_all)
            u_ok_all = np.isfinite(u_all)
            c_ok_all = np.isfinite(c_all)
            outer_means: list[float] = []
            for gu in cfg.gate_tuning.u_max_grid:
                for gc in cfg.gate_tuning.c_max_grid:
                    if len(matrix):
                        sel = (
                            test_base & finite_r & u_ok_all & c_ok_all
                            & (u_all <= float(gu)) & (c_all < float(gc))
                        )
                        outer_means.append(float(netr_all[sel].mean()) if sel.any() else 0.0)
                    else:
                        outer_means.append(0.0)
            if outer_means:
                selection_outer_trial_rows.append({
                    "fold": int(fold.index),
                    "slice_month": str(fold.label).split("..")[0],
                    "trial_means": outer_means,
                })
        train_df = matrix.loc[train_mask].reset_index(drop=True)
        val_df = matrix.loc[val_mask].reset_index(drop=True)
        test_df = matrix.loc[test_mask].reset_index(drop=True)
        rec["n_train"] = int(len(train_df))
        rec["n_val"] = int(len(val_df))
        rec["n_test_candidates"] = int(len(test_df))

        if model_enabled and len(train_df) >= int(cfg.walkforward.min_train_samples):
            bundle, val_info = train_meta_label(train_df, val_df, fnames, cfg.model)
            rec["threshold"] = float(bundle.threshold)
            rec["val_trades"] = int(val_info.get("val_trades", 0))
            rec["val_net_expectancy"] = float(val_info.get("val_net_expectancy", 0.0))
            rec["val_win_rate"] = float(val_info.get("val_win_rate", 0.0))
            rec["val_sufficient"] = bool(val_info.get("val_sufficient", False))
            if not rec["val_sufficient"]:
                # fail-closed: an unvalidated threshold must not gate test trades
                rec["status"] = "insufficient_val"
                fold_records.append(rec)
                continue
            # stage + publish immutable fold model
            stage = staged_root / f"fold_{fold.index:02d}"
            save_bundle(bundle, stage)
            files = {"metadata.json": stage / "metadata.json"}
            if (stage / "model.txt").exists():
                files["model.txt"] = stage / "model.txt"
            meta = {
                "fold": int(fold.index),
                "label": fold.label,
                "threshold": float(bundle.threshold),
                "n_train": int(len(train_df)),
                "n_val": int(len(val_df)),
                "val_trades": int(val_info.get("val_trades", 0)),
                "val_net_expectancy": float(val_info.get("val_net_expectancy", 0.0)),
                "config_hash": chash,
                "train_end_ms": int(fold.train_end_ms),
                "val_end_ms": int(fold.val_end_ms),
                "feature_names": list(fnames),
            }
            version_id = f"fold_{fold.index:02d}"
            try:
                registry.publish(version_id, files, meta)
            except FileExistsError:
                # immutable: only reuse an existing version if it verifies and
                # belongs to the same config hash
                if not registry.verify(version_id):
                    raise RuntimeError(f"existing registry version {version_id} failed verification")
                existing_meta = json.loads((registry.version_dir(version_id) / "manifest.json").read_text(encoding="utf-8")).get("metadata", {})
                if existing_meta.get("config_hash") != chash:
                    raise RuntimeError(
                        f"registry version {version_id} belongs to a different config hash; use a new --out dir"
                    )
            if len(test_df):
                probs = predict_proba(bundle, test_df)
                sel = probs >= float(bundle.threshold)
                for row, prob, keep in zip(test_df.itertuples(index=False), probs, sel):
                    if not bool(keep):
                        continue
                    key = (str(row.symbol), int(row.ts_ms))
                    sig_map[key] = (
                        int(row.direction), float(row.score),
                        float(row.sl_dist), float(row.atr),
                    )
        else:
            rec["status"] = "no_model" if model_enabled else "model_disabled"
        fold_records.append(rec)

    # 5) continuous OOS backtest over [first test_start, last test_end)
    market = MarketData.from_panels(
        panel, list(cfg.universe.symbols), funding,
        exec_bars_by_symbol=exec_bars, mark_by_symbol=mark_bars,
    )
    bt = SMCv4Backtester(market, cfg)
    span_start = int(folds[0].test_start_ms)
    span_end = int(folds[-1].test_end_ms)

    def gate_fn_b0(symbol, i, ts_ms, backtester=None):
        fid = fold_for_ts(folds, int(ts_ms))
        if fid in gate_by_fold:
            return gate_by_fold[fid]
        return (float(cfg.strategy.u_max), float(cfg.strategy.c_max))

    b0_res = bt.run(span_start, span_end, signal_fn=None, gate_fn=gate_fn_b0)
    b0_rounds = b0_res["rounds"]
    _annotate_fold(b0_rounds, folds)
    _annotate_funding_complete(b0_rounds, funding, cfg)
    b0_metrics = round_metrics(b0_rounds, initial_equity=cfg.risk.initial_equity)
    b0_fold_stats = fold_summary(b0_rounds, folds)
    b0_verdict = gate_verdict(b0_metrics, cfg.gates, b0_fold_stats)
    b0_attr = attribution(b0_rounds, initial_equity=cfg.risk.initial_equity)

    b1_rounds: list[dict] = []
    b1_metrics: dict[str, Any] = {}
    b1_verdict: dict[str, Any] | None = None
    b1_fold_stats: dict[str, Any] | None = None
    b1_attr: dict[str, Any] = {}
    if model_enabled:
        def model_signal_fn(symbol, i, ts_ms, backtester):
            return sig_map.get((symbol, int(ts_ms)))

        b1_res = bt.run(span_start, span_end, signal_fn=model_signal_fn)
        b1_rounds = b1_res["rounds"]
        _annotate_fold(b1_rounds, folds)
        _annotate_funding_complete(b1_rounds, funding, cfg)
        b1_metrics = round_metrics(b1_rounds, initial_equity=cfg.risk.initial_equity)
        b1_fold_stats = fold_summary(b1_rounds, folds)
        b1_verdict = gate_verdict(b1_metrics, cfg.gates, b1_fold_stats)
        b1_attr = attribution(b1_rounds, initial_equity=cfg.risk.initial_equity)

    # 6) monthly slice secondary validation (rolling natural months)
    b0_monthly = monthly_slice_metrics(
        b0_rounds, folds, initial_equity=float(cfg.risk.initial_equity),
    )
    b1_monthly = (
        monthly_slice_metrics(b1_rounds, folds, initial_equity=float(cfg.risk.initial_equity))
        if model_enabled else None
    )
    monthly_rows: list[dict[str, Any]] = []
    for arm, block in (("B0", b0_monthly), ("B1", b1_monthly)):
        if block is None:
            continue
        for row in block.get("slices", []):
            monthly_rows.append({"arm": arm, **row})
    if monthly_rows:
        pd.DataFrame(monthly_rows).to_csv(out / "monthly_slices.csv", index=False)
    else:
        pd.DataFrame(columns=["arm", "fold", "slice_month", "trades", "win_rate", "net_pnl",
                              "max_drawdown", "max_drawdown_pct"]).to_csv(out / "monthly_slices.csv", index=False)

    # 6b) nested selection validation + aggregate DSR/PBO diagnostics
    selection_validation_summary: dict[str, Any] = {
        "enabled": sv_enabled,
        "method": "monthly_weighted_lookback_nested_is_oos",
        "exclude_recent_days": int(cfg.selection_validation.exclude_recent_days),
        "is_end_day": int(cfg.selection_validation.is_end_day),
        "overlap_policy": "additive",
        "windows": window_definitions(cfg),
        "n_folds": len(selection_folds),
        "n_selected": int(sum(1 for s in selection_folds if s.get("reason") == "selected")),
        "n_fallback": int(sum(1 for s in selection_folds if s.get("reason") != "selected")),
        "window3_full_coverage_folds": int(sum(
            1 for s in selection_folds
            if (s.get("window_stats") or {}).get("window3_full_coverage")
        )),
        "folds": selection_folds,
        "aggregate_nested_dsr": None,
        "aggregate_nested_pbo": None,
        "aggregate_outer_dsr": None,
        "aggregate_outer_pbo": None,
        "dsr": None,
        "pbo": None,
    }
    if sv_enabled and selection_trial_rows:
        n_trials = len(selection_trial_rows[0]["trial_means"])
        matrix_rows = [r["trial_means"] for r in selection_trial_rows if len(r["trial_means"]) == n_trials]
        trial_matrix = np.asarray(matrix_rows, dtype=float)
        if trial_matrix.size:
            selection_validation_summary["aggregate_nested_dsr"] = deflated_sharpe_ratio(trial_matrix)
            selection_validation_summary["aggregate_nested_pbo"] = pbo_cscv(
                trial_matrix,
                n_blocks=int(cfg.selection_validation.pbo_blocks),
                max_combinations=int(cfg.selection_validation.pbo_max_combinations),
                seed=int(cfg.selection_validation.seed),
            )
        grid_labels = [f"u{float(u):g}_c{float(c):g}" for u in cfg.gate_tuning.u_max_grid for c in cfg.gate_tuning.c_max_grid]
        trial_df_rows = []
        for r in selection_trial_rows:
            row = {"fold": r["fold"], "slice_month": r["slice_month"]}
            row.update({grid_labels[i]: r["trial_means"][i] for i in range(min(n_trials, len(r["trial_means"])))})
            trial_df_rows.append(row)
        if trial_df_rows:
            pd.DataFrame(trial_df_rows).to_csv(out / "selection_trial_matrix.csv", index=False)
    if sv_enabled and selection_outer_trial_rows:
        n_trials_o = len(selection_outer_trial_rows[0]["trial_means"])
        outer_matrix_rows = [
            r["trial_means"] for r in selection_outer_trial_rows
            if len(r["trial_means"]) == n_trials_o
        ]
        outer_matrix = np.asarray(outer_matrix_rows, dtype=float)
        if outer_matrix.size:
            selection_validation_summary["aggregate_outer_dsr"] = deflated_sharpe_ratio(outer_matrix)
            selection_validation_summary["aggregate_outer_pbo"] = pbo_cscv(
                outer_matrix,
                n_blocks=int(cfg.selection_validation.pbo_blocks),
                max_combinations=int(cfg.selection_validation.pbo_max_combinations),
                seed=int(cfg.selection_validation.seed),
            )
        grid_labels_outer = [
            f"u{float(u):g}_c{float(c):g}"
            for u in cfg.gate_tuning.u_max_grid for c in cfg.gate_tuning.c_max_grid
        ]
        outer_df_rows = []
        for r in selection_outer_trial_rows:
            row = {"fold": r["fold"], "slice_month": r["slice_month"]}
            row.update({
                grid_labels_outer[i]: r["trial_means"][i]
                for i in range(min(n_trials_o, len(r["trial_means"])))
            })
            outer_df_rows.append(row)
        if outer_df_rows:
            pd.DataFrame(outer_df_rows).to_csv(out / "selection_outer_trial_matrix.csv", index=False)
    selection_validation_summary["dsr"] = (
        selection_validation_summary["aggregate_outer_dsr"]
        or selection_validation_summary["aggregate_nested_dsr"]
    )
    selection_validation_summary["pbo"] = (
        selection_validation_summary["aggregate_outer_pbo"]
        or selection_validation_summary["aggregate_nested_pbo"]
    )
    _write_json(out / "selection_validation.json", selection_validation_summary)

    # 6c) write core artifacts
    pd.DataFrame(fold_records).to_csv(out / "folds.csv", index=False)
    if gate_rows_all:
        pd.DataFrame(gate_rows_all).to_csv(out / "gate_tuning.csv", index=False)
    else:
        pd.DataFrame(columns=["fold", "u_max", "c_max", "trades", "net_expectancy", "net_lcb",
                              "win_rate", "eligible"]).to_csv(out / "gate_tuning.csv", index=False)
    _rounds_to_df(b0_rounds).to_csv(out / "trades_b0.csv", index=False)
    _rounds_to_df(b1_rounds).to_csv(out / "trades_b1.csv", index=False)
    _write_json(out / "config.json", {"config": config_to_dict(cfg), "config_hash": chash})

    overall = "REJECT"
    if model_enabled and b1_verdict is not None and b1_verdict.get("pass"):
        overall = "PASS"
    elif not model_enabled:
        overall = "B0_ONLY"
    summary: dict[str, Any] = {
        "run_meta": {
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "elapsed_sec": None,
            "config_hash": chash,
            "name": cfg.name,
            "version": cfg.version,
            "baseline_id": cfg.strategy.baseline_id,
            "exit_fill_model": "v5_tp1_limit_tp2_market_sl_market_tp1_fallback",
            "tp1_fraction": float(cfg.strategy.tp1_fraction),
            "tp1_fallback": bool(cfg.strategy.tp1_fallback),
            "gate_tuning_enabled": bool(cfg.gate_tuning.enabled),
            "gate_selection_split": cfg.gate_tuning.selection_split,
            "selection_validation_enabled": bool(sv_enabled),
            "walkforward_test_months": int(cfg.walkforward.test_months),
            "walkforward_step_months": int(cfg.walkforward.step_months),
            "symbols": list(cfg.universe.symbols),
            "venue": cfg.universe.venue,
            "timeframe": cfg.universe.timeframe,
            "execution_timeframe": str(cfg.data.execution_timeframe),
        },
        "data_audit": {
            "ok": bool(audit.get("ok")),
            "errors": list(audit.get("errors", [])),
            "bars": audit.get("bars", []),
            "funding": audit.get("funding", []),
        },
        "panel": pman,
        "candidate_stats": candidate_stats,
        "gate_tuning": {
            "enabled": bool(cfg.gate_tuning.enabled),
            "selection_split": cfg.gate_tuning.selection_split,
            "objective": cfg.gate_tuning.objective,
            "min_trades": int(cfg.gate_tuning.min_trades),
            "u_max_grid": list(cfg.gate_tuning.u_max_grid),
            "c_max_grid": list(cfg.gate_tuning.c_max_grid),
            "fold_selection": {
                str(k): {"u_max": v[0], "c_max": v[1]} for k, v in sorted(gate_by_fold.items())
            },
        },
        "selection_validation": selection_validation_summary,
        "monthly_slices": {
            "b0": b0_monthly,
            "b1": b1_monthly,
        },
        "folds": fold_records,
        "b0": {
            "metrics": b0_metrics,
            "verdict": b0_verdict,
            "fold_stats": b0_fold_stats,
            "attribution": b0_attr,
            "halted": bool(b0_res.get("halted", False)),
        },
        "b1": {
            "enabled": bool(model_enabled),
            "metrics": b1_metrics,
            "verdict": b1_verdict,
            "fold_stats": b1_fold_stats,
            "attribution": b1_attr,
            "n_gated_signals": int(len(sig_map)),
        } if model_enabled else None,
        "overall_verdict": overall,
        "n_factors": int(len(factor_ic)),
    }
    summary["run_meta"]["elapsed_sec"] = round(time.time() - t0, 2)
    _write_json(out / "summary.json", summary)
    _write_report(out / "report.md", cfg, summary)
    write_manifest(out, {"config_hash": chash, "overall_verdict": overall})
    # independent Gatekeeper post-run verification (recomputes metrics/gates,
    # checks manifest/config/data hashes/holdout; fail-closed on any mismatch).
    gov_verdict = verify_run(out, spec_path, mode="research", out=out / "governance_verdict.json")
    # append-only experiment ledger (every run counts; multiple-testing awareness)
    try:
        ledger_row = {
            "ts_utc": summary["run_meta"]["generated_utc"],
            "config_hash": chash,
            "baseline_id": cfg.strategy.baseline_id,
            "gate_tuning_enabled": bool(cfg.gate_tuning.enabled),
            "fold_gate_params": {
                str(k): {"u_max": v[0], "c_max": v[1]} for k, v in sorted(gate_by_fold.items())
            },
            "out_dir": str(out),
            "verdict": overall,
            "governance_verdict": {
                "pass": bool(gov_verdict.get("pass")),
                "policy_hash": gov_verdict.get("policy_hash"),
                "verdict_sha256": gov_verdict.get("verdict_sha256"),
            },
            "b0_metrics": {k: b0_metrics.get(k) for k in (
                "trades", "win_rate", "net_pnl", "net_expectancy", "profit_factor",
                "max_drawdown_pct", "bootstrap_net_lcb", "bootstrap_month_lcb",
            )},
            "b1_metrics": ({k: b1_metrics.get(k) for k in (
                "trades", "win_rate", "net_pnl", "net_expectancy", "profit_factor",
                "max_drawdown_pct", "bootstrap_net_lcb", "bootstrap_month_lcb",
            )} if model_enabled else None),
        }
        with open(out.parent / "ledger.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(_jsonable(ledger_row), sort_keys=True, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 - ledger must not break the run artifacts
        pass
    return summary
