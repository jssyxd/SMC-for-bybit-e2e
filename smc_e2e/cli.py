"""Command line interface: ``python -m smc_e2e <command>``."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import config_hash, load_config
from .execution.bybit import to_instrument_id, normalize_symbol
from .evaluation.walkforward import parse_date_ms
from .risk.engine import BYBIT_SPECS, MAKER_FEE_RATE, TAKER_FEE_RATE
from . import __version__


def _default_config_path() -> str:
    here = Path(__file__).resolve().parent.parent
    cand = here / "configs" / "e2e_bybit.yaml"
    return str(cand)


def cmd_version(args) -> int:
    print(f"smc_e2e {__version__}")
    return 0


def cmd_audit_data(args) -> int:
    from .data.bybit import audit_universe

    cfg = load_config(args.config)
    report = audit_universe(cfg)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    else:
        print(f"data audit: {'PASS' if report['ok'] else 'FAIL'}  venue={report['venue']} product={report['product']}")
        for b in report["bars"]:
            if b.get("error"):
                print(f"  {b.get('symbol')} {b.get('timeframe')}: ERROR {b['error']}")
                continue
            print(
                f"  {b['symbol']:8s} {b['timeframe']:4s} rows={b['rows']:7d} "
                f"{b['first_utc']} -> {b['last_close_utc']} gaps={b['gap_count']} "
                f"dups={b['duplicates']} ohlc_bad={b['ohlc_violations']} ok={b['ok']}"
            )
        for f in report["funding"]:
            if f.get("error"):
                print(f"  funding {f.get('symbol')}: ERROR {f['error']}")
                continue
            print(
                f"  funding {f['symbol']:8s} rows={f['rows']:6d} {f['first_utc']} -> {f['last_utc']} "
                f"interval={f['median_interval_hours']}h gaps={f['gap_count']} ok={f['ok']}"
            )
        for e in report.get("execution", []):
            if e.get("error"):
                print(f"  exec {e.get('kind')} {e.get('symbol')}: ERROR {e['error']}")
            else:
                print(
                    f"  exec {e.get('kind')} {e.get('symbol'):8s} rows={e.get('rows'):7d} "
                    f"{e.get('first_utc')} -> {e.get('last_close_utc')} gaps={e.get('gap_count')} "
                    f"dups={e.get('duplicates')} ohlc_bad={e.get('ohlc_violations')} ok={e.get('ok')}"
                )
        if report["errors"]:
            print("errors:")
            for e in report["errors"]:
                print(f"  - {e}")
    return 0 if report.get("ok") else 1


def cmd_factors(args) -> int:
    from .features.factor_eval import compute_factor_ic
    from .features.panel import feature_names_for
    from .pipeline.e2e import prepare_panel

    cfg = load_config(args.config)
    _bars, _funding, _smc, panel = prepare_panel(cfg)
    ic = compute_factor_ic(panel, list(feature_names_for(cfg)), horizon_bars=args.horizon, cfg=cfg)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        ic.to_csv(out, index=False)
        print(f"wrote {out} ({len(ic)} factors)")
    print(ic.head(20).to_string(index=False))
    return 0


def cmd_backtest(args) -> int:
    from .pipeline.e2e import run_baseline_backtest

    cfg = load_config(args.config)
    res = run_baseline_backtest(cfg, start=args.start, end=args.end)
    m = res["metrics"]
    print(json.dumps({
        "config_hash": res["config_hash"][:16],
        "start_ms": res["start_ms"],
        "end_ms": res["end_ms"],
        "halted": res["halted"],
        "metrics": {
            k: (round(v, 6) if isinstance(v, float) else v)
            for k, v in m.items()
        },
    }, indent=2, sort_keys=True))
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "metrics.json").write_text(json.dumps(m, indent=2, sort_keys=True), encoding="utf-8")
        import pandas as pd

        pd.DataFrame(res["rounds"]).to_csv(out / "trades_b0.csv", index=False)
        print(f"wrote {out}")
    return 0


def cmd_e2e(args) -> int:
    from .pipeline.e2e import run_e2e

    cfg = load_config(args.config)
    summary = run_e2e(cfg, out_dir=args.out, max_folds=args.max_folds, skip_model=args.skip_model)
    b0 = summary["b0"]["metrics"]
    print(f"run complete: out={args.out} verdict={summary['overall_verdict']} "
          f"elapsed={summary['run_meta']['elapsed_sec']}s")
    print(f"  B0: trades={b0['trades']} wr={b0['win_rate']:.4f} net={b0['net_pnl']:.2f} "
          f"ev={b0['net_expectancy']:.4f} pf={b0['profit_factor']:.3f} "
          f"maxDD%={b0['max_drawdown_pct'] * 100:.2f}")
    if summary.get("b1"):
        b1 = summary["b1"]["metrics"]
        print(f"  B1: trades={b1['trades']} wr={b1['win_rate']:.4f} net={b1['net_pnl']:.2f} "
              f"ev={b1['net_expectancy']:.4f} pf={b1['profit_factor']:.3f} "
              f"maxDD%={b1['max_drawdown_pct'] * 100:.2f}")
        v = summary["b1"]["verdict"]
        print(f"  B1 gates: {'PASS' if v['pass'] else 'REJECT'} failed={v['failed_checks']}")
    return 0


def cmd_fetch_1m(args) -> int:
    from .data.bybit_next import DEFAULT_1M_ROOT, fetch_1m_bars
    from .config import DEFAULT_SYMBOLS

    symbols = tuple(args.symbols) if args.symbols else DEFAULT_SYMBOLS
    start_ms, end_ms = parse_date_ms(args.start), parse_date_ms(args.end)
    for sym in symbols:
        rep = fetch_1m_bars(
            sym, start_ms, end_ms, args.out_root or DEFAULT_1M_ROOT,
            page_limit=args.page_limit, sleep_s=args.sleep,
        )
        print(
            f"{sym} 1m rows={rep['rows']} {rep['first_utc']} -> {rep['last_close_utc']} "
            f"gaps={rep['gap_count']} ok={rep['ok']} sha256={rep['sha256'][:12]}"
        )
        if not rep.get("ok"):
            return 1
    return 0


def cmd_tick_archive(args) -> int:
    from .data.bybit_next import DEFAULT_TICK_ROOT, load_tick_archive_day

    rep = load_tick_archive_day(
        args.symbol, args.date, args.out_root or DEFAULT_TICK_ROOT, max_rows=args.max_rows,
    )
    print(
        f"{args.symbol} {args.date} ticks rows={rep['rows']} "
        f"{rep['first_utc']} -> {rep['last_utc']} ok={rep['ok']} sha256={rep['sha256'][:12]}"
    )
    return 0 if rep.get("ok") else 1


def cmd_backfill_data(args) -> int:
    from .data.bybit_backfill import DEFAULT_STAGING_ROOT, backfill_data
    from .config import DEFAULT_SYMBOLS

    symbols = tuple(args.symbols) if args.symbols else DEFAULT_SYMBOLS
    start_ms, end_ms = parse_date_ms(args.start), parse_date_ms(args.end)
    kinds = tuple(args.kinds) if args.kinds else ("1m", "mark", "funding")
    results = backfill_data(
        start_ms, end_ms, symbols=symbols,
        staging_root=args.out_root or DEFAULT_STAGING_ROOT,
        workers=args.workers, part_workers=args.part_workers, kinds=kinds,
    )
    manifest = results.get("manifest", {})
    counts = manifest.get("counts", {})
    print(json.dumps({
        "manifest": manifest.get("path"),
        "counts": counts,
        "holdout_cutoff_ms": manifest.get("holdout_cutoff_ms"),
    }, indent=2, sort_keys=True))
    return 0 if counts.get("all_ok") else 1


def cmd_backfill_tick_l2(args) -> int:
    from .config import DEFAULT_SYMBOLS
    from .data.bybit_tick_l2 import DEFAULT_STAGING_ROOT, backfill_tick_l2

    symbols = tuple(args.symbols) if args.symbols else DEFAULT_SYMBOLS
    start_ms, end_ms = parse_date_ms(args.start), parse_date_ms(args.end)
    kinds = tuple(args.kinds) if args.kinds else ("ticks", "l2")
    res = backfill_tick_l2(
        symbols, start_ms, end_ms,
        staging_root=args.out_root or DEFAULT_STAGING_ROOT,
        kinds=kinds, workers=args.workers, force=args.force, keep_raw=args.keep_raw,
        l2_raw_only=args.l2_raw_only,
        log=lambda msg: print(msg, flush=True),
    )
    summary = {
        "ok": bool(res.get("ok")),
        "ticks": {k: res.get("ticks", {}).get(k) for k in ("files", "rows", "ok", "errors")} if "ticks" in res else None,
        "l2": {
            **{k: res.get("l2", {}).get(k) for k in ("files", "rows", "events", "raw_bytes", "raw_only", "ok", "complete", "errors")},
            "missing": len(res.get("l2", {}).get("missing", [])),
        } if "l2" in res else None,
        "manifest": res.get("manifest_path"),
        "manifest_counts": res.get("manifest", {}).get("counts"),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0 if res.get("ok") else 1


def cmd_audit_tick_l2(args) -> int:
    from .data.bybit_tick_l2 import DEFAULT_STAGING_ROOT, build_tick_l2_manifest

    start_ms = parse_date_ms(args.start) if args.start else None
    end_ms = parse_date_ms(args.end) if args.end else None
    manifest = build_tick_l2_manifest(
        args.out_root or DEFAULT_STAGING_ROOT, start_ms=start_ms, end_ms=end_ms,
    )
    if args.json:
        print(json.dumps(manifest, indent=2, sort_keys=True))
    else:
        print(
            f"tick/L2 manifest: {'PASS' if manifest['all_ok'] else 'FAIL'} "
            f"files={manifest['counts']['files']} ticks={manifest['counts']['ticks']} "
            f"l2={manifest['counts']['l2']} rows={manifest['counts']['rows']} "
            f"bytes={manifest['counts']['bytes']}"
        )
        for e in manifest["files"]:
            if not e.get("ok"):
                print(f"  FAIL {e['kind']} {e['symbol']} {e['date']} rows={e.get('rows')} ok={e.get('ok')}")
    return 0 if manifest.get("all_ok") else 1


def cmd_bybit_specs(args) -> int:
    cfg = load_config(args.config)
    out = {
        "venue": cfg.universe.venue,
        "product": cfg.universe.product,
        "fees": {"maker_fee_rate": MAKER_FEE_RATE, "taker_fee_rate": TAKER_FEE_RATE},
        "symbols": {},
    }
    for s in cfg.universe.symbols:
        out["symbols"][s] = {
            "instrument_id": to_instrument_id(s),
            "alias": f"{normalize_symbol(s)}.LINEAR",
            "spec": BYBIT_SPECS[s],
        }
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="smc_e2e", description="SMC v4 Bybit E2E pipeline")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("version", help="print package version")
    sp.set_defaults(func=cmd_version)

    sp = sub.add_parser("audit-data", help="audit Bybit OHLCV + funding invariant")
    sp.add_argument("--config", default=_default_config_path())
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_audit_data)

    sp = sub.add_parser("factors", help="compute factor IC / RankIC screen")
    sp.add_argument("--config", default=_default_config_path())
    sp.add_argument("--out", default=None)
    sp.add_argument("--horizon", type=int, default=16)
    sp.set_defaults(func=cmd_factors)

    sp = sub.add_parser("backtest", help="run frozen SMC v4 baseline backtest")
    sp.add_argument("--config", default=_default_config_path())
    sp.add_argument("--start", default=None)
    sp.add_argument("--end", default=None)
    sp.add_argument("--out", default=None)
    sp.set_defaults(func=cmd_backtest)

    sp = sub.add_parser("e2e", help="run full E2E cycle (data -> model -> backtest -> report)")
    sp.add_argument("--config", default=_default_config_path())
    sp.add_argument("--out", default="reports/e2e/bybit_v1")
    sp.add_argument("--max-folds", type=int, default=None)
    sp.add_argument("--skip-model", action="store_true")
    sp.set_defaults(func=cmd_e2e)

    sp = sub.add_parser("bybit-specs", help="print Bybit instrument specs / naming")
    sp.add_argument("--config", default=_default_config_path())
    sp.set_defaults(func=cmd_bybit_specs)

    sp = sub.add_parser("fetch-1m", help="download/audit Bybit 1m klines into research staging")
    sp.add_argument("--start", required=True, help="UTC date/datetime inclusive")
    sp.add_argument("--end", required=True, help="UTC date/datetime exclusive (before holdout)")
    sp.add_argument("--symbols", nargs="*", default=None)
    sp.add_argument("--out-root", default=None)
    sp.add_argument("--page-limit", type=int, default=1000)
    sp.add_argument("--sleep", type=float, default=0.12)
    sp.set_defaults(func=cmd_fetch_1m)

    sp = sub.add_parser("tick-archive", help="download one Bybit public archive tick day (research-guarded)")
    sp.add_argument("--symbol", required=True)
    sp.add_argument("--date", required=True, help="YYYY-MM-DD UTC")
    sp.add_argument("--out-root", default=None)
    sp.add_argument("--max-rows", type=int, default=None)
    sp.set_defaults(func=cmd_tick_archive)

    sp = sub.add_parser("backfill-data", help="full research backfill of Bybit 1m/mark/funding + manifest")
    sp.add_argument("--start", default="2021-12-21")
    sp.add_argument("--end", default="2026-12-25")
    sp.add_argument("--symbols", nargs="*", default=None)
    sp.add_argument("--kinds", nargs="*", default=None)
    sp.add_argument("--workers", type=int, default=6)
    sp.add_argument("--part-workers", type=int, default=8)
    sp.add_argument("--out-root", default=None)
    sp.set_defaults(func=cmd_backfill_data)

    sp = sub.add_parser("backfill-tick-l2", help="full research backfill of Bybit per-trade ticks + L2 orderbook archive (daily files + manifest)")
    sp.add_argument("--start", required=True, help="UTC date/datetime inclusive (before holdout)")
    sp.add_argument("--end", required=True, help="UTC date/datetime exclusive (<= holdout start)")
    sp.add_argument("--symbols", nargs="*", default=None)
    sp.add_argument("--kinds", nargs="*", default=None, help="ticks l2 (default both)")
    sp.add_argument("--workers", type=int, default=4)
    sp.add_argument("--force", action="store_true")
    sp.add_argument("--keep-raw", action="store_true", help="keep raw ob500/ob200 zip archives beside parquet")
    sp.add_argument("--l2-raw-only", action="store_true",
                    help="for l2: retain complete raw ob500/ob200 zips only (no delta parquet)")
    sp.add_argument("--out-root", default=None, help="staging root (default data_staging)")
    sp.set_defaults(func=cmd_backfill_tick_l2)

    sp = sub.add_parser("audit-tick-l2", help="rebuild/print ticks + L2 manifest audit")
    sp.add_argument("--start", default=None)
    sp.add_argument("--end", default=None)
    sp.add_argument("--out-root", default=None)
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_audit_tick_l2)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
