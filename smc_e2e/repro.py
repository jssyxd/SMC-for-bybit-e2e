"""Deep reproducibility validation and self-contained archive builder.

This module is intentionally independent from the protected governance tree:
it *reads* governance policy/verdict evidence and verifies the archived run
end-to-end, but never changes gates, risk, costs, holdout or policy files.

Usage:
    python -m smc_e2e.repro build --bundle-dir /path/to/bundle [--run-dir ...]
    python -m smc_e2e.repro validate --bundle-dir /path/to/bundle [--out ...]

The validation report is JSON with one entry per check under ``checks`` and a
top-level ``ok`` flag.  It is run locally before upload and can also be run
inside a Kaggle kernel against the attached read-only dataset.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

try:  # optional in minimal notebook environments
    import lightgbm as lgb
except Exception:  # pragma: no cover - notebook fallback
    lgb = None

__all__ = [
    "HOLDOUT_START_MS",
    "sha256_file",
    "verify_manifest",
    "validate_bundle",
    "build_bundle",
    "main",
]

HOLDOUT_START_MS = 1798156800000  # 2026-12-25T00:00:00Z
PROTECTED_POLICY_HASH = "6c12c63f9a5d294e46c647fc1beeae77e8603d5f52589f47cfba497aee5621b9"

REQUIRED_RUN_FILES = [
    "config.json",
    "data_audit.json",
    "experiment_spec.json",
    "folds.csv",
    "gate_tuning.csv",
    "manifest.json",
    "monthly_slices.csv",
    "selection_validation.json",
    "selection_trial_matrix.csv",
    "selection_outer_trial_matrix.csv",
    "trades_b0.csv",
    "trades_b1.csv",
    "summary.json",
    "governance_verdict.json",
    "report.md",
    "walkforward_slices_kaggle.ipynb",
]
REQUIRED_SLICE_FILES = [
    "slice_params.csv",
    "slice_params.json",
    "monthly_slice_metrics.csv",
    "model_weights_summary.csv",
    "model_feature_importance.csv",
    "lookahead_audit.csv",
    "all_trades_b0.csv",
    "all_trades_b1.csv",
    "slice_manifest.json",
]


def sha256_file(path: str | Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _load_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _add(checks: list[dict[str, Any]], cid: str, ok: bool, **details: Any) -> None:
    checks.append({"id": cid, "ok": bool(ok), "details": details})


def _close(a: float, b: float, tol: float = 1e-6) -> bool:
    try:
        return math.isclose(float(a), float(b), rel_tol=tol, abs_tol=tol)
    except Exception:
        return False


def _ms(iso_or_ms: Any) -> int | None:
    if iso_or_ms is None:
        return None
    if isinstance(iso_or_ms, (int, float)) and not isinstance(iso_or_ms, bool):
        return int(iso_or_ms)
    try:
        ts = pd.Timestamp(str(iso_or_ms))
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        return int(ts.value // 1_000_000)
    except Exception:
        return None


def _ignored_manifest_path(rel: str) -> bool:
    parts = Path(rel).parts
    return (
        rel in ("MANIFEST.sha256", "dataset-metadata.json")
        or "__pycache__" in parts
        or ".pytest_cache" in parts
        or rel.endswith((".pyc", ".pyo"))
        or rel in ("repro_validated.json",)
    )


def verify_manifest(bundle_dir: str | Path) -> dict[str, Any]:
    """Verify every ``sha256  relative/path`` line in MANIFEST.sha256."""
    root = Path(bundle_dir)
    manifest = root / "MANIFEST.sha256"
    if not manifest.exists():
        return {"ok": False, "reason": "MANIFEST.sha256 missing", "files": 0}
    checked = 0
    missing: list[str] = []
    mismatched: list[dict[str, str]] = []
    bad_lines: list[str] = []
    seen: set[str] = set()
    for raw in manifest.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or len(parts[0]) != 64:
            bad_lines.append(raw[:120])
            continue
        expected, rel = parts[0].lower(), parts[1].strip().lstrip("*")
        if rel.startswith("./"):
            rel = rel[2:]
        p = root / rel
        # Never allow a manifest entry to escape the bundle root.
        try:
            p.resolve().relative_to(root.resolve())
        except Exception:
            bad_lines.append(raw[:120])
            continue
        if rel in seen:
            bad_lines.append(f"duplicate: {rel}")
            continue
        seen.add(rel)
        checked += 1
        if not p.exists():
            missing.append(rel)
            continue
        actual = sha256_file(p)
        if actual != expected:
            mismatched.append({"path": rel, "expected": expected, "actual": actual})
    n_files = sum(
        1 for x in root.rglob("*")
        if x.is_file() and not _ignored_manifest_path(x.relative_to(root).as_posix())
    )
    unlisted = []
    if len(seen) != n_files:
        # Report only count mismatch; listing all is noisy for large bundles.
        unlisted = [f"manifest entries={len(seen)} files={n_files}"]
    return {
        "ok": not missing and not mismatched and not bad_lines and not unlisted,
        "files_checked": checked,
        "files_on_disk": n_files,
        "missing": missing[:20],
        "mismatched": mismatched[:20],
        "bad_lines": bad_lines[:20],
        "unlisted_count": max(0, n_files - len(seen)),
    }


def _resolve_bundle_data(bundle: Path, rec: dict[str, Any]) -> Path | None:
    """Map an audit entry from its original absolute path to the bundle copy."""
    kind = rec.get("kind") or ""
    sym = rec.get("symbol")
    tf = rec.get("timeframe")
    if not sym:
        return None
    if kind == "1m" or (rec.get("path", "").endswith("_1m.parquet") and "bybit_1m" in rec.get("path", "")):
        p = bundle / "data" / "execution_1m" / sym / "1m" / f"{sym}_1m.parquet"
    elif kind == "mark" or "mark" in rec.get("path", ""):
        p = bundle / "data" / "mark_1m" / sym / "1m" / f"{sym}_mark_1m.parquet"
    elif "funding" in rec.get("path", ""):
        p = bundle / "data" / "funding" / sym / f"{sym}_funding_rate.parquet"
    else:
        p = bundle / "data" / "governed_lake" / sym / str(tf) / f"{sym}_{tf}.parquet"
    return p if p.exists() else None


def _check_data(bundle: Path, run_dir: Path, checks: list[dict[str, Any]]) -> dict[str, Any]:
    audit = _load_json(run_dir / "data_audit.json")
    _add(checks, "data_audit_ok", bool(audit.get("ok")), errors=audit.get("errors", [])[:5])
    bars = audit.get("bars") or []
    funding = audit.get("funding") or []
    execution = audit.get("execution") or []
    _add(checks, "data_audit_coverage",
         len(bars) >= 9 and len(funding) >= 3 and len(execution) >= 6,
         bars=len(bars), funding=len(funding), execution=len(execution))

    bar_mismatch: list[str] = []
    bar_bad_rows: list[str] = []
    for b in bars:
        p = _resolve_bundle_data(bundle, b)
        if p is None:
            bar_mismatch.append(f"missing:{b.get('symbol')}/{b.get('timeframe')}")
            continue
        if sha256_file(p) != b.get("sha256"):
            bar_mismatch.append(f"sha:{b.get('symbol')}/{b.get('timeframe')}")
        try:
            meta = pq.read_metadata(p)
            if int(meta.num_rows) != int(b.get("rows", -1)):
                bar_bad_rows.append(f"{b.get('symbol')}/{b.get('timeframe')}:{meta.num_rows}!={b.get('rows')}")
        except Exception as exc:
            bar_bad_rows.append(f"{b.get('symbol')}/{b.get('timeframe')}:{exc}")
    _add(checks, "governed_lake_hashes_match_audit", not bar_mismatch, mismatches=bar_mismatch[:10])
    _add(checks, "governed_lake_row_counts", not bar_bad_rows, mismatches=bar_bad_rows[:10])

    fund_mismatch = []
    fund_bad = []
    for f in funding:
        p = _resolve_bundle_data(bundle, f)
        if p is None or sha256_file(p) != f.get("sha256"):
            fund_mismatch.append(str(f.get("symbol")))
            continue
        meta = pq.read_metadata(p)
        if int(meta.num_rows) != int(f.get("rows", -1)):
            fund_bad.append(f"{f.get('symbol')}:{meta.num_rows}!={f.get('rows')}")
    _add(checks, "funding_hashes_match_audit", not fund_mismatch, mismatches=fund_mismatch)
    _add(checks, "funding_row_counts", not fund_bad, mismatches=fund_bad)

    exec_mismatch = []
    exec_bad = []
    exec_future = []
    exec_rows_ok = True
    for e in execution:
        p = _resolve_bundle_data(bundle, e)
        if p is None or sha256_file(p) != e.get("sha256"):
            exec_mismatch.append(f"{e.get('symbol')}/{e.get('kind')}")
            continue
        try:
            meta = pq.read_metadata(p)
            n = int(meta.num_rows)
            if n != int(e.get("rows", -1)):
                exec_bad.append(f"{e.get('symbol')}/{e.get('kind')}:{n}!={e.get('rows')}")
            if e.get("kind") in ("1m", "mark") and n < 2_600_000:
                exec_rows_ok = False
            # Read only timestamp column to prove nothing crosses holdout.
            ts = pq.read_table(p, columns=["timestamp"]).column(0).to_numpy()
            if len(ts) and int(ts.max()) >= HOLDOUT_START_MS:
                exec_future.append(f"{e.get('symbol')}/{e.get('kind')}:{int(ts.max())}")
        except Exception as exc:
            exec_bad.append(f"{e.get('symbol')}/{e.get('kind')}:{exc}")
    _add(checks, "execution_hashes_match_audit", not exec_mismatch, mismatches=exec_mismatch[:10])
    _add(checks, "execution_row_counts", not exec_bad and exec_rows_ok, mismatches=exec_bad[:10])
    _add(checks, "execution_data_before_holdout", not exec_future, future=exec_future[:10])

    future_bars = [
        f"{b.get('symbol')}/{b.get('timeframe')}"
        for b in bars if b.get("last_close_ms") is not None and int(b["last_close_ms"]) > HOLDOUT_START_MS
    ]
    future_fund = [
        str(f.get("symbol")) for f in funding
        if f.get("last_ms") is not None and int(f["last_ms"]) > HOLDOUT_START_MS
    ]
    _add(checks, "governed_funding_before_holdout", not future_bars and not future_fund,
         future_bars=future_bars, future_funding=future_fund)

    # Frozen governed snapshot manifest written by the bundle builder.
    gman = bundle / "data" / "manifests" / "governed_lake_manifest.json"
    if gman.exists():
        gj = _load_json(gman)
        bad = []
        for it in gj.get("files", []):
            p = bundle / "data" / "governed_lake" / it["path"]
            if not p.exists() or sha256_file(p) != it["sha256"]:
                bad.append(it["path"])
        _add(checks, "frozen_governed_manifest", not bad, n=len(gj.get("files", [])), bad=bad[:10])
    else:
        _add(checks, "frozen_governed_manifest", False, reason="missing")

    # Full 2-year tick/L2 manifest (archive keeps the manifest; full raw files are
    # external due to ~491 GB size, with production-window files bundled).
    tman_path = bundle / "data" / "manifests" / "tick_l2-manifest.json"
    if tman_path.exists():
        tm = _load_json(tman_path)
        counts = tm.get("counts", {})
        _add(checks, "tick_l2_manifest_all_ok", bool(tm.get("all_ok")), counts=counts)
        _add(checks, "tick_l2_full_scale_coverage",
             int(counts.get("files", 0)) >= 4500
             and int(counts.get("ticks", 0)) >= 2200
             and int(counts.get("l2", 0)) >= 2200
             and int(counts.get("rows", 0)) >= 3_000_000_000,
             ticks=counts.get("ticks"), l2=counts.get("l2"), rows=counts.get("rows"))
        entries = tm.get("files", [])
        bad_entries = [e for e in entries if not e.get("ok")]
        dates = sorted({str(e.get("date")) for e in entries if e.get("date")})
        span_days = len(dates)
        _add(checks, "tick_l2_entries_ok", not bad_entries, n=len(entries), bad=len(bad_entries))
        _add(checks, "tick_l2_span_at_least_two_years",
             bool(dates) and span_days >= 740 and dates[0] <= "2024-12-01" and dates[-1] >= "2026-12-24",
             first=dates[0] if dates else None, last=dates[-1] if dates else None, days=span_days)
        # Ensure the production 2024-04-02 files bundled for Nautilus replay match
        # the entries recorded in the full manifest.
        prod_bad = []
        by_key = {(e.get("symbol"), e.get("date"), e.get("kind")): e for e in entries}
        for sym in ("BTCUSDT", "ETHUSDT", "BNBUSDT"):
            for kind, sub in (("ticks", "ticks"), ("l2", "l2")):
                rec = by_key.get((sym, "2024-04-02", kind))
                if rec:
                    fp = bundle / "data" / "production" / sub / sym / "archive" / (
                        f"{sym}_2024-04-02_trades.parquet" if kind == "ticks" else f"{sym}_2024-04-02_l2.parquet"
                    )
                    if fp.exists() and sha256_file(fp) != rec.get("sha256"):
                        prod_bad.append(str(fp.name))
        _add(checks, "production_files_match_full_manifest_hash", not prod_bad, bad=prod_bad)
    else:
        _add(checks, "tick_l2_manifest_all_ok", False, reason="missing")

    dm_path = bundle / "data" / "manifests" / "data-manifest.json"
    if dm_path.exists():
        dm = _load_json(dm_path)
        dcounts = dm.get("counts") or {}
        _add(checks, "staging_data_manifest_all_ok",
             bool(dm.get("all_ok", dcounts.get("all_ok"))),
             counts=dcounts)
    else:
        _add(checks, "staging_data_manifest_all_ok", False, reason="missing")
    return audit


def _check_trades_and_metrics(
    bundle: Path,
    run_dir: Path,
    compare_dir: Path | None,
    checks: list[dict[str, Any]],
    skip_gatekeeper: bool = False,
) -> dict[str, Any]:
    summary = _load_json(run_dir / "summary.json")
    spec = _load_json(run_dir / "experiment_spec.json")
    ledger = run_dir / "monthly_slices.csv"
    monthly = pd.read_csv(ledger)
    t0 = pd.read_csv(run_dir / "trades_b0.csv")
    t1 = pd.read_csv(run_dir / "trades_b1.csv")

    required = {
        "fold", "symbol", "direction", "signal_ts_ms", "entry_ts_ms", "exit_ts_ms",
        "entry_px", "qty_total", "sl", "tp1", "tp2", "net_pnl", "fees", "funding",
        "gross_pnl", "win", "outcome",
    }
    _add(checks, "trade_ledgers_required_columns",
         required.issubset(t0.columns) and required.issubset(t1.columns))
    _add(checks, "trade_ledgers_non_empty", len(t0) > 0 and len(t1) > 0,
         b0_trades=len(t0), b1_trades=len(t1))

    bad_b0 = []
    bad_b1 = []
    for name, df in (("b0", t0), ("b1", t1)):
        if len(df) == 0:
            continue
        # Net accounting: net = gross - fees - funding
        err = (df["net_pnl"] - (df["gross_pnl"] - df["fees"] - df["funding"])).abs()
        if float(err.max()) > 1e-4:
            (bad_b0 if name == "b0" else bad_b1).append(f"accounting_max={float(err.max())}")
        for col in ("signal_ts_ms", "entry_ts_ms", "exit_ts_ms"):
            mx = int(pd.to_numeric(df[col], errors="coerce").max())
            if mx >= HOLDOUT_START_MS:
                (bad_b0 if name == "b0" else bad_b1).append(f"{col}_future:{mx}")
        if df[["entry_px", "qty_total", "sl", "tp1", "tp2", "net_pnl"]].isna().any().any():
            (bad_b0 if name == "b0" else bad_b1).append("nan_required")
        folds = set(pd.to_numeric(df["fold"], errors="coerce").astype(int).unique())
        if not folds.issubset(set(range(36))):
            (bad_b0 if name == "b0" else bad_b1).append("bad_fold_ids")
    _add(checks, "trades_b0_ledger_integrity", not bad_b0, errors=bad_b0[:10])
    _add(checks, "trades_b1_ledger_integrity", not bad_b1, errors=bad_b1[:10])

    # B1 is the model-gated arm: fewer trades than B0 (signals can differ in
    # entry timing because B0 may be blocked by concurrency when B1 is not).
    _add(checks, "b1_trade_count_below_b0", len(t1) < len(t0),
         b0=len(t0), b1=len(t1))

    # Summary aggregates must match trade CSV aggregates.
    metric_checks = []
    for arm, df, key in (("b0", t0, "b0"), ("b1", t1, "b1")):
        m = summary.get(key, {}).get("metrics", {})
        exp = {
            "trades": float(len(df)),
            "wins": float(df["win"].astype(bool).sum()),
            "win_rate": float(df["win"].astype(bool).mean()) if len(df) else 0.0,
            "gross_pnl": float(df["gross_pnl"].sum()),
            "fees": float(df["fees"].sum()),
            "funding": float(df["funding"].sum()),
            "net_pnl": float(df["net_pnl"].sum()),
            "net_expectancy": float(df["net_pnl"].mean()) if len(df) else 0.0,
        }
        for k, v in exp.items():
            if not _close(m.get(k, float("nan")), v, 1e-4):
                metric_checks.append(f"{arm}.{k}: summary={m.get(k)} csv={v}")
    _add(checks, "summary_metrics_match_trade_csv", not metric_checks, mismatches=metric_checks[:12])

    # Monthly ledger must reconcile to trade CSV per fold / arm.
    monthly_bad = []
    for arm, df in (("B0", t0), ("B1", t1)):
        agg = df.groupby("fold", as_index=False).agg(
            trades=("net_pnl", "size"), wins=("win", "sum"),
            gross_pnl=("gross_pnl", "sum"), fees=("fees", "sum"),
            funding=("funding", "sum"), net_pnl=("net_pnl", "sum"),
        )
        msub = monthly[monthly["arm"] == arm].set_index("fold").sort_index()
        for row in agg.to_dict("records"):
            f = int(row["fold"])
            if f not in msub.index:
                monthly_bad.append(f"{arm}:fold{f}:missing")
                continue
            m = msub.loc[f]
            for k in ("trades", "wins", "gross_pnl", "fees", "funding", "net_pnl"):
                if not _close(m.get(k), row[k], 1e-4):
                    monthly_bad.append(f"{arm}:fold{f}:{k}")
                            # monthly ledger is rounded to 6 decimals in places
                    break
    _add(checks, "monthly_slices_reconcile_trade_csv", not monthly_bad, mismatches=monthly_bad[:12])

    # Protected gate verdict consistency.
    b1_verdict = summary.get("b1", {}).get("verdict", {})
    b0_verdict = summary.get("b0", {}).get("verdict", {})
    b1_failed = sorted([k for k, v in (b1_verdict.get("checks") or {}).items() if not v])
    b0_failed = sorted([k for k, v in (b0_verdict.get("checks") or {}).items() if not v])
    _add(checks, "overall_verdict_is_reject", summary.get("overall_verdict") == "REJECT",
         verdict=summary.get("overall_verdict"))
    _add(checks, "b1_gate_rejection_recorded",
         not bool(b1_verdict.get("pass", False)) and bool(b1_failed),
         failed_gates=b1_failed)
    _add(checks, "b0_gate_rejection_recorded", bool(b0_failed), failed_gates=b0_failed)

    # Governance verdict JSON written by the Gatekeeper post-run.
    gov_path = run_dir / "governance_verdict.json"
    gov = _load_json(gov_path) if gov_path.exists() else {}
    gov_pass = bool(gov.get("pass"))
    _add(checks, "governance_verdict_pass", gov_pass,
         failed_checks=gov.get("failed_checks", []), policy_hash=gov.get("policy_hash"))
    _add(checks, "governance_holdout_not_used",
         spec.get("holdout_used") is False and gov.get("holdout_used") in (None, False),
         spec_holdout_used=spec.get("holdout_used"))
    _add(checks, "protected_policy_hash_unchanged",
         spec.get("protected_policy_hash") == PROTECTED_POLICY_HASH
         and gov.get("policy_hash") in (None, PROTECTED_POLICY_HASH),
         spec=spec.get("protected_policy_hash"), gov=gov.get("policy_hash"))

    # Optional live Gatekeeper recomputation (available in the repo environment,
    # may be unavailable/skip in the read-only Kaggle kernel).
    gk = Path("/opt/smc-governance/gatekeeper.py")
    if not skip_gatekeeper and gk.exists() and (run_dir / "experiment_spec.json").exists():
        try:
            proc = subprocess.run(
                [sys.executable, str(gk), "verify-run", "--run-dir", str(run_dir),
                 "--spec", str(run_dir / "experiment_spec.json")],
                capture_output=True, text=True, timeout=180,
            )
            out = proc.stdout
            obj = {}
            try:
                obj = json.loads(out)
            except Exception:
                start = out.find("{")
                if start >= 0:
                    obj = json.loads(out[start:])
            _add(checks, "gatekeeper_verify_run_pass",
                 proc.returncode == 0 and bool(obj.get("pass")),
                 returncode=proc.returncode,
                 failed_checks=obj.get("failed_checks", []),
                 checks_summary={k: v for k, v in (obj.get("checks") or {}).items() if not v})
        except Exception as exc:
            _add(checks, "gatekeeper_verify_run_pass", False, error=str(exc))
    else:
        _add(checks, "gatekeeper_verify_run_pass", True,
             skipped=True, reason="gatekeeper not present in this environment")

    # Compare frozen canonical run against the previously committed run.
    if compare_dir is not None and compare_dir.exists():
        cmp_summary = _load_json(compare_dir / "summary.json")
        metric_bad = []
        for arm in ("b0", "b1"):
            a = summary.get(arm, {}).get("metrics", {})
            b = cmp_summary.get(arm, {}).get("metrics", {})
            for k in ("trades", "wins", "win_rate", "net_pnl", "net_expectancy",
                      "gross_pnl", "fees", "funding", "profit_factor",
                      "max_drawdown", "max_drawdown_pct", "sharpe"):
                if k in b and not _close(a.get(k, float("nan")), b.get(k), 1e-7):
                    metric_bad.append(f"{arm}.{k}: {a.get(k)} vs {b.get(k)}")
        _add(checks, "frozen_vs_original_metrics_identical", not metric_bad, mismatches=metric_bad[:12])
        _add(checks, "frozen_vs_original_config_hash_identical",
             summary.get("run_meta", {}).get("config_hash")
             == cmp_summary.get("run_meta", {}).get("config_hash"),
             frozen=summary.get("run_meta", {}).get("config_hash"),
             original=cmp_summary.get("run_meta", {}).get("config_hash"))
        hash_bad = []
        for fn in ("trades_b0.csv", "trades_b1.csv", "folds.csv", "monthly_slices.csv",
                   "selection_validation.json", "gate_tuning.csv"):
            pa, pb = run_dir / fn, compare_dir / fn
            if pa.exists() and pb.exists() and sha256_file(pa) != sha256_file(pb):
                hash_bad.append(fn)
        _add(checks, "frozen_vs_original_artifacts_identical", not hash_bad, changed=hash_bad)
    return summary


def _check_walkforward(run_dir: Path, checks: list[dict[str, Any]]) -> None:
    folds = pd.read_csv(run_dir / "folds.csv")
    sel = _load_json(run_dir / "selection_validation.json")
    slices = run_dir / "slices"
    audit = pd.read_csv(slices / "lookahead_audit.csv") if (slices / "lookahead_audit.csv").exists() else pd.DataFrame()
    params = pd.read_csv(slices / "slice_params.csv") if (slices / "slice_params.csv").exists() else pd.DataFrame()

    _add(checks, "walkforward_36_monthly_slices",
         len(folds) == 36 and len(sel.get("folds", [])) == 36,
         n_folds=len(folds))
    _add(checks, "walkforward_no_fallback_selection",
         int(sel.get("n_fallback", 0)) == 0 and int(sel.get("n_selected", 0)) == 36,
         n_selected=sel.get("n_selected"), n_fallback=sel.get("n_fallback"))
    _add(checks, "selection_nested_dsr_pbo_present",
         bool((sel.get("aggregate_nested_dsr") or {}).get("n_periods") == 36)
         and bool((sel.get("aggregate_nested_pbo") or {}).get("n_splits") == 70),
         nested_dsr=(sel.get("aggregate_nested_dsr") or {}).get("dsr"),
         nested_pbo=(sel.get("aggregate_nested_pbo") or {}).get("pbo"))
    _add(checks, "selection_outer_dsr_pbo_present",
         bool((sel.get("aggregate_outer_dsr") or {}).get("n_periods") == 36)
         and bool((sel.get("aggregate_outer_pbo") or {}).get("n_splits") == 70),
         outer_dsr=(sel.get("aggregate_outer_dsr") or {}).get("dsr"),
         outer_pbo=(sel.get("aggregate_outer_pbo") or {}).get("pbo"))

    # Independently recompute DSR/PBO from the archived 36 x 30 trial matrices.
    try:
        from .evaluation.overfitting import deflated_sharpe_ratio, pbo_cscv
        recomp_bad = []
        for label, fn in (("nested", "selection_trial_matrix.csv"),
                          ("outer", "selection_outer_trial_matrix.csv")):
            mp = run_dir / fn
            if not mp.exists():
                recomp_bad.append(f"{label}:missing")
                continue
            mdf = pd.read_csv(mp)
            cols = [c for c in mdf.columns if c not in ("fold", "slice_month")]
            mat = mdf[cols].to_numpy(dtype=float)
            if mat.shape != (36, 30):
                recomp_bad.append(f"{label}:shape={mat.shape}")
                continue
            dsr_ref = sel.get(f"aggregate_{label}_dsr") or {}
            pbo_ref = sel.get(f"aggregate_{label}_pbo") or {}
            dsr = deflated_sharpe_ratio(mat, selected_trial=dsr_ref.get("selected_trial"))
            pbo = pbo_cscv(mat, n_blocks=8)
            if dsr_ref.get("dsr") is None or dsr.get("dsr") is None or not _close(dsr["dsr"], dsr_ref["dsr"], 1e-9):
                recomp_bad.append(f"{label}:dsr:{dsr.get('dsr')}!={dsr_ref.get('dsr')}")
            if pbo_ref.get("pbo") is None or pbo.get("pbo") is None or not _close(pbo["pbo"], pbo_ref["pbo"], 1e-9):
                recomp_bad.append(f"{label}:pbo:{pbo.get('pbo')}!={pbo_ref.get('pbo')}")
        _add(checks, "dsr_pbo_independently_recomputed", not recomp_bad, mismatches=recomp_bad[:10])
    except Exception as exc:
        _add(checks, "dsr_pbo_independently_recomputed", False, error=str(exc))

    # Mechanical no-lookahead checks directly on folds.csv.
    bad = []
    for _, r in folds.iterrows():
        tr_end = _ms(r.get("train_end_utc"))
        va_start = _ms(r.get("val_start_utc"))
        va_end = _ms(r.get("val_end_utc"))
        te_start = _ms(r.get("test_start_utc"))
        te_end = _ms(r.get("test_end_utc"))
        if None in (tr_end, va_start, va_end, te_start, te_end):
            bad.append(f"fold{r.get('index')}:missing_time")
            continue
        if not (tr_end <= va_start <= va_end <= te_start < te_end):
            bad.append(f"fold{r.get('index')}:order")
        if te_end > HOLDOUT_START_MS + 1:  # test_end exclusive may equal cutoff
            bad.append(f"fold{r.get('index')}:holdout")
    _add(checks, "folds_temporal_order_and_before_holdout", not bad, errors=bad[:10])

    # Validate the exact T-2d selection cutoff and nested IS/OOS monthly windows.
    sel_folds = sel.get("folds", [])
    cutoff_bad = []
    window_bad = []
    for f in sel_folds:
        idx = int(f.get("fold", -1))
        ws = f.get("window_stats") or {}
        if idx < 0 or idx >= len(folds):
            cutoff_bad.append(f"bad_fold:{idx}")
            continue
        te_start = _ms(folds.iloc[idx].get("test_start_utc"))
        cutoff = ws.get("selection_cutoff_ms")
        if cutoff is None or te_start is None or int(cutoff) != int(te_start) - 2 * 86_400_000:
            cutoff_bad.append(f"fold{idx}:{cutoff}!={None if te_start is None else te_start - 2 * 86400000}")
        wins = ws.get("windows") or []
        names = [w.get("name") for w in wins]
        if names != ["window1", "window2", "window3"]:
            window_bad.append(f"fold{idx}:names={names}")
        else:
            if [float(w.get("weight")) for w in wins] != [1.0, 0.5, 0.2]:
                window_bad.append(f"fold{idx}:weights")
            if not bool(ws.get("window3_full_coverage")):
                window_bad.append(f"fold{idx}:window3_coverage")
            # IS/OOS rows exist in each window
            if any(int(w.get("is_rows", 0)) <= 0 or int(w.get("oos_rows", 0)) <= 0 for w in wins):
                window_bad.append(f"fold{idx}:empty_is_oos")
    _add(checks, "selection_cutoff_is_exact_t_minus_2d", not cutoff_bad, errors=cutoff_bad[:10])
    _add(checks, "selection_windows_weights_and_monthly_is_oos", not window_bad, errors=window_bad[:10])

    if len(audit):
        _add(checks, "lookahead_audit_all_pass",
             len(audit) == 36 and bool(audit["no_lookahead"].astype(bool).all()),
             n=len(audit), failed=audit[~audit["no_lookahead"].astype(bool)].to_dict("records")[:3])
    else:
        _add(checks, "lookahead_audit_all_pass", False, reason="missing")

    # Slice params must agree with folds and be in the allowed grids.
    grid_bad = []
    if len(params):
        u_grid = [0.2, 0.25, 0.3, 0.35, 0.4, 0.45]
        c_grid = [0.15, 0.2, 0.25, 0.3, 0.35]
        for _, p in params.iterrows():
            f = int(p["fold"])
            r = folds.iloc[f]
            if not _close(p.get("gate_u_max"), r.get("gate_u_max"), 0) or not _close(p.get("gate_c_max"), r.get("gate_c_max"), 0):
                grid_bad.append(f"fold{f}:gate_mismatch")
            if float(p["gate_u_max"]) not in u_grid or float(p["gate_c_max"]) not in c_grid:
                grid_bad.append(f"fold{f}:outside_grid")
            if not _close(p.get("model_threshold"), r.get("threshold"), 1e-12):
                grid_bad.append(f"fold{f}:threshold_mismatch")
    else:
        grid_bad.append("missing_params")
    _add(checks, "slice_params_match_folds_and_grid", not grid_bad, errors=grid_bad[:10])
    # Each fold's per-slice trade CSV must reproduce its slice of the aggregate ledger.
    parity_bad = []
    for arm, agg_fn in (("b0", "trades_b0.csv"), ("b1", "trades_b1.csv")):
        agg_p = run_dir / agg_fn
        if not agg_p.exists():
            parity_bad.append(f"missing:{agg_fn}")
            continue
        agg = pd.read_csv(agg_p)
        for f in range(36):
            fp = slices / f"fold_{f:02d}" / f"trades_{arm}.csv"
            if not fp.exists():
                parity_bad.append(f"{arm}:fold{f:02d}:missing")
                continue
            one = pd.read_csv(fp)
            ref = agg[pd.to_numeric(agg["fold"], errors="coerce").astype(int) == f].reset_index(drop=True)
            if len(one) != len(ref):
                parity_bad.append(f"{arm}:fold{f:02d}:rows:{len(one)}!={len(ref)}")
                continue
            for col in ("symbol", "direction", "signal_ts_ms", "entry_ts_ms", "exit_ts_ms", "net_pnl"):
                if col in ref.columns and col in one.columns:
                    if col == "net_pnl":
                        a = pd.to_numeric(one[col], errors="coerce").to_numpy(dtype=float)
                        b = pd.to_numeric(ref[col], errors="coerce").to_numpy(dtype=float)
                        if not np.allclose(a, b, rtol=0.0, atol=1e-9, equal_nan=True):
                            parity_bad.append(f"{arm}:fold{f:02d}:{col}")
                            break
                    else:
                        a = one[col].astype(str).reset_index(drop=True)
                        b = ref[col].astype(str).reset_index(drop=True)
                        if not a.equals(b):
                            parity_bad.append(f"{arm}:fold{f:02d}:{col}")
                            break
    _add(checks, "per_slice_trade_csvs_match_aggregate", not parity_bad, mismatches=parity_bad[:12])


def _check_models(run_dir: Path, compare_dir: Path | None, checks: list[dict[str, Any]]) -> None:
    slices = run_dir / "slices"
    sm = _load_json(slices / "slice_manifest.json") if (slices / "slice_manifest.json").exists() else {}
    ms = pd.read_csv(slices / "model_weights_summary.csv") if (slices / "model_weights_summary.csv").exists() else pd.DataFrame()
    fi = pd.read_csv(slices / "model_feature_importance.csv") if (slices / "model_feature_importance.csv").exists() else pd.DataFrame()
    _add(checks, "slices_model_summary_present", len(ms) == 36 and len(fi) >= 36 * 58,
         summary_rows=len(ms), importance_rows=len(fi))
    missing_models = []
    tree_bad = []
    hash_bad = []
    for f in range(36):
        fd = slices / f"fold_{f:02d}"
        mp = fd / "model.txt"
        meta_p = fd / "metadata.json"
        if not mp.exists() or not meta_p.exists():
            missing_models.append(f"fold_{f:02d}")
            continue
        meta = _load_json(meta_p)
        if meta.get("model_sha256") and meta["model_sha256"] != sha256_file(mp):
            hash_bad.append(f"fold_{f:02d}:meta_sha")
        if lgb is not None:
            try:
                bs = lgb.Booster(model_file=str(mp))
                dump = bs.dump_model()
                nt = len(dump.get("tree_info") or [])
                nf = len(bs.feature_name())
                if nt != 150 or nf != 58:
                    tree_bad.append(f"fold_{f:02d}:trees={nt},features={nf}")
            except Exception as exc:
                tree_bad.append(f"fold_{f:02d}:load:{exc}")
    _add(checks, "all_36_lightgbm_models_present", not missing_models, missing=missing_models)
    _add(checks, "all_models_150_trees_58_features", not tree_bad, errors=tree_bad[:10])
    _add(checks, "model_manifest_hashes_match", not hash_bad, errors=hash_bad[:10])
    # slice_params model_sha256 must match the actual frozen booster file.
    params_p = slices / "slice_params.csv"
    param_hash_bad = []
    if params_p.exists():
        sp = pd.read_csv(params_p)
        for _, r in sp.iterrows():
            f = int(r["fold"])
            mp = slices / f"fold_{f:02d}" / "model.txt"
            if mp.exists() and str(r.get("model_sha256", "")) != sha256_file(mp):
                param_hash_bad.append(f"fold_{f:02d}")
    else:
        param_hash_bad.append("missing_params")
    _add(checks, "slice_params_model_hashes_match", not param_hash_bad, errors=param_hash_bad[:10])
    if compare_dir is not None and (compare_dir / "slices").exists():
        changed = []
        for f in range(36):
            pa = slices / f"fold_{f:02d}" / "model.txt"
            pb = compare_dir / "slices" / f"fold_{f:02d}" / "model.txt"
            if pa.exists() and pb.exists() and sha256_file(pa) != sha256_file(pb):
                changed.append(f"fold_{f:02d}")
        _add(checks, "frozen_vs_original_model_weights_identical", not changed, changed=changed)
    if sm:
        _add(checks, "slice_manifest_lookahead_ok", bool(sm.get("lookahead_ok")) and not sm.get("lookahead_failed_folds"),
             failed=sm.get("lookahead_failed_folds"))


def _check_nautilus_and_artifacts(bundle: Path, checks: list[dict[str, Any]]) -> None:
    pre_p = bundle / "reports" / "nautilus_v2_preflight.json"
    par_p = bundle / "reports" / "nautilus_v5_parity.json"
    prod_dirs = sorted((bundle / "reports").glob("nautilus_prod_*"))
    prod_p = prod_dirs[-1] / "report.json" if prod_dirs else None
    pre = _load_json(pre_p) if pre_p.exists() else {}
    par = _load_json(par_p) if par_p.exists() else {}
    prod = _load_json(prod_p) if prod_p and prod_p.exists() else {}
    _add(checks, "nautilus_preflight_pass", bool(pre.get("pass")), version=pre.get("nautilus_version"))
    fixtures_raw = par.get("fixtures") or []
    fixtures = list(fixtures_raw.values()) if isinstance(fixtures_raw, dict) else list(fixtures_raw)
    passed_fixtures = sum(1 for x in fixtures if isinstance(x, dict) and (x.get("pass") is True or (x.get("comparison") or {}).get("pass") is True))
    par_checks = par.get("checks") or {}
    _add(checks, "nautilus_v5_parity_checks",
         bool(par.get("pass")) and len(fixtures) == 10 and passed_fixtures == len(fixtures)
         and bool(par_checks.get("nautilus_version_pinned", True))
         and all(bool(v) for v in par_checks.values()),
         n_fixtures=len(fixtures), passed_fixtures=passed_fixtures,
         n_checks=len(par_checks), passed_checks=sum(1 for v in par_checks.values() if v))
    _add(checks, "nautilus_production_report_pass",
         bool(prod.get("pass")) and bool(prod.get("checks", {}).get("pnl_matches_account", True)),
         pass_=prod.get("pass"), report_checks=prod.get("checks"))
    # Production data files must be present.
    needed = []
    for sym in ("BTCUSDT", "ETHUSDT", "BNBUSDT"):
        needed.append(bundle / "data" / "production" / "ticks" / sym / "archive" / f"{sym}_2024-04-02_trades.parquet")
        needed.append(bundle / "data" / "production" / "l2" / sym / "archive" / f"{sym}_2024-04-02_l2.parquet")
        needed.append(bundle / "data" / "production" / "l2" / sym / "archive" / f"{sym}_2024-04-02_l2_depth20_1000ms.parquet")
    _add(checks, "production_tick_l2_files_present", all(p.exists() for p in needed),
         missing=[str(p.relative_to(bundle)) for p in needed if not p.exists()])

    # Governance policy snapshot (read-only evidence; protects auditability).
    pol_dir = bundle / "governance" / "policy" / "v1"
    policies = sorted(pol_dir.glob("*.json")) if pol_dir.exists() else []
    _add(checks, "governance_policy_snapshot_present", len(policies) >= 5,
         files=[p.name for p in policies])


def validate_bundle(
    bundle_dir: str | Path,
    *,
    out_path: str | Path | None = None,
    run_name: str = "bybit_1m_monthly_v1_frozen",
    compare_name: str | None = "bybit_1m_monthly_v1",
    skip_gatekeeper: bool = False,
) -> dict[str, Any]:
    bundle = Path(bundle_dir)
    checks: list[dict[str, Any]] = []
    _add(checks, "bundle_exists", bundle.is_dir(), path=str(bundle))

    man = verify_manifest(bundle)
    _add(checks, "bundle_manifest_sha256", bool(man.get("ok")), **{k: v for k, v in man.items() if k != "ok"})

    run_dir = bundle / "reports" / "e2e" / run_name
    compare_dir = bundle / "reports" / "e2e" / compare_name if compare_name else None
    missing_run = [fn for fn in REQUIRED_RUN_FILES if not (run_dir / fn).exists()]
    missing_slices = [fn for fn in REQUIRED_SLICE_FILES if not (run_dir / "slices" / fn).exists()]
    _add(checks, "canonical_run_artifacts_present", not missing_run, missing=missing_run)
    _add(checks, "canonical_slices_artifacts_present", not missing_slices, missing=missing_slices)

    if run_dir.exists():
        _check_data(bundle, run_dir, checks)
        _check_trades_and_metrics(bundle, run_dir, compare_dir, checks,
                                  skip_gatekeeper=skip_gatekeeper)
        _check_walkforward(run_dir, checks)
        _check_models(run_dir, compare_dir, checks)
    _check_nautilus_and_artifacts(bundle, checks)

    failed = [c for c in checks if not c["ok"]]
    report = {
        "schema": "smc_e2e.repro_validation.v1",
        "generated_utc": _now_utc(),
        "bundle_dir": str(bundle),
        "run_name": run_name,
        "ok": not failed,
        "n_checks": len(checks),
        "n_passed": len(checks) - len(failed),
        "n_failed": len(failed),
        "failed_checks": [c["id"] for c in failed],
        "checks": checks,
    }
    if out_path is not None:
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_text(json.dumps(report, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    return report


# ---------------------------------------------------------------------------
# Bundle builder
# ---------------------------------------------------------------------------

def _copy_tree(src: Path, dst: Path) -> None:
    if src.exists():
        shutil.copytree(src, dst, dirs_exist_ok=True)


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def _write_manifest(bundle: Path) -> None:
    lines = []
    for p in sorted(bundle.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(bundle).as_posix()
        if _ignored_manifest_path(rel):
            continue
        lines.append(f"{sha256_file(p)}  {rel}")
    (bundle / "MANIFEST.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_bundle(
    bundle_dir: str | Path,
    *,
    repo: str | Path = ".",
    run_name: str = "bybit_1m_monthly_v1_frozen",
    compare_name: str = "bybit_1m_monthly_v1",
    include_raw_production_zips: bool = False,
) -> dict[str, Any]:
    """Create a self-contained Kaggle-ready reproducibility bundle."""
    repo = Path(repo).resolve()
    bundle = Path(bundle_dir).resolve()
    if bundle.exists():
        # Governance snapshot files may carry read-only modes; restore owner write.
        for p in [bundle, *bundle.rglob("*")]:
            try:
                p.chmod(p.stat().st_mode | 0o200 | (0o100 if p.is_dir() else 0))
            except Exception:
                pass
        shutil.rmtree(bundle)
    bundle.mkdir(parents=True)

    # Source snapshot (tracked files plus new uncommitted files in selected dirs).
    for name in ("README.md", "CHANGELOG.md", "requirements.txt", ".env.example", ".gitignore"):
        p = repo / name
        if p.exists():
            _copy_file(p, bundle / "source" / name)
    for d in ("smc_e2e", "configs", "tests", "docs", "backtest", "strategy", "research", "v5", "deploy", "dashboard", "data"):
        src = repo / d
        if not src.exists():
            continue
        for p in src.rglob("*"):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo") or ".pytest_cache" in p.parts:
                continue
            _copy_file(p, bundle / "source" / p.relative_to(repo))

    # Data: governed lake snapshot, 1m/mark/funding staging, manifests.
    _copy_tree(repo / "data_staging" / "frozen_governed_lake_20261226",
               bundle / "data" / "governed_lake")
    _copy_tree(repo / "data_staging" / "bybit_1m", bundle / "data" / "execution_1m")
    _copy_tree(repo / "data_staging" / "bybit_mark", bundle / "data" / "mark_1m")
    _copy_tree(repo / "data_staging" / "bybit_funding", bundle / "data" / "funding")
    for fn in ("data-manifest.json", "tick_l2-manifest.json"):
        p = repo / "data_staging" / fn
        if p.exists():
            _copy_file(p, bundle / "data" / "manifests" / fn)

    # Write frozen governed lake manifest (paths relative to data/governed_lake).
    (bundle / "data" / "manifests").mkdir(parents=True, exist_ok=True)
    gov_files = []
    gsrc = bundle / "data" / "governed_lake"
    for p in sorted(gsrc.rglob("*.parquet")):
        gov_files.append({
            "path": p.relative_to(gsrc).as_posix(),
            "sha256": sha256_file(p),
            "bytes": p.stat().st_size,
            "rows": int(pq.read_metadata(p).num_rows),
        })
    (bundle / "data" / "manifests" / "governed_lake_manifest.json").write_text(
        json.dumps({"schema": "smc_e2e.governed_snapshot.v1",
                    "holdout_start_ms": HOLDOUT_START_MS,
                    "files": gov_files}, indent=2) + "\n", encoding="utf-8")

    # Production Nautilus window files (2024-04-02) + audit JSONs.
    for sym in ("BTCUSDT", "ETHUSDT", "BNBUSDT"):
        tsrc = repo / "data_staging" / "bybit_ticks" / sym / "archive"
        for suffix in ("trades.parquet", "trades.audit.json"):
            p = tsrc / f"{sym}_2024-04-02_{suffix}"
            if p.exists():
                _copy_file(p, bundle / "data" / "production" / "ticks" / sym / "archive" / p.name)
        lsrc = repo / "data_staging" / "bybit_l2" / sym / "archive"
        names = [
            f"{sym}_2024-04-02_l2.parquet",
            f"{sym}_2024-04-02_l2_depth20_1000ms.parquet",
            f"{sym}_2024-04-02_l2.audit.json",
        ]
        if include_raw_production_zips:
            names.append(f"{sym}_2024-04-02_ob500.data.zip")
        for fn in names:
            p = lsrc / fn
            if p.exists():
                _copy_file(p, bundle / "data" / "production" / "l2" / sym / "archive" / p.name)

    # Reports: canonical run + original run + nautilus/preflight/validation etc.
    for name in (run_name, compare_name):
        src = repo / "reports" / "e2e" / name
        if src.exists():
            _copy_tree(src, bundle / "reports" / "e2e" / name)
    # Selected top-level reports.
    for p in (repo / "reports").glob("*"):
        if p.is_file():
            _copy_file(p, bundle / "reports" / p.name)
    for p in (repo / "reports").glob("nautilus_prod_*"):
        if p.is_dir():
            _copy_tree(p, bundle / "reports" / p.name)
    for name in ("nautilus_v2_preflight.json", "nautilus_v5_parity.json"):
        src = repo / "reports" / name
        if src.exists():
            _copy_file(src, bundle / "reports" / name)

    # Governance policy snapshot (no vault / no audit log secrets).
    pol_src = Path("/opt/smc-governance/policy/v1")
    if pol_src.exists():
        _copy_tree(pol_src, bundle / "governance" / "policy" / "v1")
    lock = Path("/opt/smc-governance/LOCK.json")
    if lock.exists():
        _copy_file(lock, bundle / "governance" / "LOCK.json")

    # Kaggle dataset metadata + README + reproduction shell script.
    kaggle_meta = {
        "title": "SMC v4 Bybit Repro 20261227",
        "id": "opclown1/smc-v4-bybit-repro-20261227",
        "licenses": [{"name": "CC0-1.0"}],
        "subtitle": "Frozen pre-holdout SMC v4 Bybit 1m/mark/funding + production tick/L2 replay archive",
        "description": (
            "Self-contained reproducibility archive for SMC v4 Bybit BTCUSDT/ETHUSDT/BNBUSDT "
            "15m signal / 1m execution V5 exits: frozen governed 15m/1h/4h lake snapshot, "
            "1m OHLCV + mark + funding (2021-12-21..2026-12-25), monthly walk-forward slices "
            "(36 months, 2024-01..2026-12) with per-slice params, trade CSVs and LightGBM weights, "
            "production 2024-04-02 trade ticks + L2 + depth snapshots, Nautilus v2 parity reports, "
            "and deep validation report. Holdout [2026-12-25, 2027-12-25) is never included."
        ),
        "isPrivate": True,
    }
    (bundle / "dataset-metadata.json").write_text(json.dumps(kaggle_meta, indent=2) + "\n", encoding="utf-8")

    readme = f"""# SMC v4 Bybit reproducibility archive

Frozen pre-holdout archive generated {_now_utc()} for commit provenance in CHANGELOG/source/.
No sealed holdout data `[2026-12-25T00:00:00Z, 2027-12-25T00:00:00Z)` is included.

## Layout

- `source/` — repository source snapshot (`smc_e2e`, configs, tests, docs, etc.).
- `data/governed_lake/` — frozen governed 15m/1h/4h bars (BTC/ETH/BNB); byte-identical to run audit hashes.
- `data/execution_1m/`, `data/mark_1m/`, `data/funding/` — full 1m OHLCV, 1m mark and 8h funding research data.
- `data/manifests/` — data manifest, full 2-year tick/L2 manifest, frozen governed manifest.
- `data/production/` — 2024-04-02 trade ticks, full L2 deltas and top-20@1s depth snapshots for Nautilus replay (raw vendor L2 zips are public/omitted to keep the Kaggle archive under upload limits).
- `reports/e2e/{run_name}/` — canonical frozen monthly walk-forward run (36 slices, 2024-01..2026-12) with `slices/`, model weights, trade CSVs and per-slice params.
- `reports/e2e/{compare_name}/` — previously committed run; identical metrics/artifacts checked by validation.
- `reports/nautilus_*` — NautilusTrader v2 preflight, V5 parity (10 fixtures + version pin = 11/11 checks), and production 12h replay.
- `reports/deep_validation_report.json` — deep reproducibility validation checks and results.
- `governance/policy/v1/` — read-only policy snapshot used by the protected Gatekeeper.
- `repro/walkforward_notebook.ipynb` — Kaggle notebook that reads this dataset and verifies/replays the artifacts.
- `repro/reproduce.sh` — local reproduction commands using the bundled code and data.
- `MANIFEST.sha256` — sha256 of every bundled file.

## Full 2-year tick/L2 archive note

The full 2024-12-01..2026-12-25 raw L2 (~389 GB) and trade-tick (~101 GB) backfill is summarized
in `data/manifests/tick_l2-manifest.json` (4,536 files, 3.3B rows, all hashes/row counts).  Due to
Kaggle dataset size limits, the full raw files are not bundled; the production 2024-04-02 replays
and all data needed to reproduce the E2E experiments are bundled.  Full re-download is supported by
`smc_e2e backfill-tick-l2` (resumable, manifest-audited).
"""
    (bundle / "README.md").write_text(readme, encoding="utf-8")

    repro = bundle / "repro"
    repro.mkdir(exist_ok=True)
    (repro / "reproduce.sh").write_text(f"""#!/usr/bin/env bash
set -euo pipefail
# Run from the archive root or any directory; all paths below are relative to this archive.
ROOT="$(cd "$(dirname "${{BASH_SOURCE[0]}}")/.." && pwd)"
export PYTHONPATH="$ROOT/source"
PY="${{PYTHON:-python3}}"
export BYBIT_DATA_ROOT="$ROOT/data/governed_lake"
export BYBIT_FUNDING_ROOT="$ROOT/data/funding"
export BYBIT_EXECUTION_ROOT="$ROOT/data/execution_1m"
export BYBIT_MARK_ROOT="$ROOT/data/mark_1m"
echo "1) validate bundled hashes and experiment evidence"
"$PY" -m smc_e2e.repro validate --bundle-dir "$ROOT" --out "$ROOT/repro_validated.json"
echo "2) re-run the canonical E2E into a writable directory (optional; ~4 min)"
if [ "${{RUN_E2E:-0}}" = "1" ]; then
  "$PY" -m smc_e2e e2e --config "$ROOT/source/configs/e2e_bybit.yaml" --out "$ROOT/repro_run"
fi
echo "done"
""", encoding="utf-8")
    os.chmod(repro / "reproduce.sh", 0o755)

    env_info = {
        "python": sys.version,
        "platform": sys.platform,
        "timestamp_utc": _now_utc(),
        "nautilus_venv": "/home/da/.venvs/nautilus-v2/bin/python",
        "nautilus_package": "nautilus_trader==2.0.0rc12",
        "note": "The bundled E2E code needs pandas, numpy, lightgbm, pyarrow, scipy, scikit-learn, pyyaml.",
    }
    (repro / "environment.json").write_text(json.dumps(env_info, indent=2) + "\n", encoding="utf-8")

    # Canonical standalone Kaggle notebook (dataset-path aware).
    nb_src = repo / "reports" / "e2e" / run_name / "walkforward_slices_kaggle.ipynb"
    if nb_src.exists():
        _copy_file(nb_src, repro / "walkforward_slices_kaggle_dataset.ipynb")
    write_walkforward_notebook(repro / "walkforward_notebook.ipynb")
    _write_manifest(bundle)
    return {"bundle_dir": str(bundle), "manifest_files": sum(1 for line in (bundle / "MANIFEST.sha256").read_text().splitlines() if line)}


def _nb_cell(kind: str, src: str) -> dict[str, Any]:
    cell: dict[str, Any] = {"cell_type": kind, "metadata": {}, "source": src.splitlines(keepends=True)}
    if kind == "code":
        cell["execution_count"] = None
        cell["outputs"] = []
    return cell


def write_walkforward_notebook(path: str | Path) -> Path:
    """Write a standalone Kaggle notebook that verifies and replays the archive."""
    cells: list[dict[str, Any]] = []
    cells.append(_nb_cell("markdown", """# SMC v4 Bybit — reproducible walk-forward, model weights and production replay

This notebook is a **read-only research reproduction** over the archived Bybit
BTCUSDT/ETHUSDT/BNBUSDT dataset (Bybit LINEAR perpetuals; signal 15m, execution 1m,
frozen V5 exits; 2024-01..2026-12 monthly walk-forward slices).

It never touches the sealed holdout `[2026-12-25T00:00:00Z, 2027-12-25T00:00:00Z)`.
No look-ahead is allowed: each calendar-month slice retrains from causal windows,
the most recent 2 days before each test month are excluded, IS/OOS nested
validation is split within each training month, and the outer test month is never
used for gate `u_max/c_max` or LightGBM threshold selection.

The notebook:
1. locates the attached dataset and verifies every file's SHA-256 from `MANIFEST.sha256`;
2. displays the frozen B0/B1 metrics and protected governance verdict;
3. displays every slice's gate/ML parameters and monthly net PnL / win rate / max drawdown;
4. loads per-slice trade CSVs and reconciles them to reported metrics;
5. verifies temporal order, exact `T-2d` selection cutoff, window weights and look-ahead audit;
6. inspects all 36 frozen LightGBM booster weight files and feature importance;
7. summarizes NautilusTrader v2 preflight / 10 V5 parity fixtures + version pin (11/11 checks) / 12h production replay;
8. runs the deep archive validation module (`smc_e2e.repro.validate_bundle`).

> Honest scope: this is research infrastructure, not an alpha claim. The frozen
> run's protected Gate verdict is **REJECT** (B1 fails net EV, PF, max drawdown,
> bootstrap/month LCB, Sharpe and positive-fold ratio). The archive preserves the
> negative result rather than tuning it away.
"""))
    cells.append(_nb_cell("code", """from pathlib import Path
import hashlib, json, os, sys
import numpy as np
import pandas as pd
pd.set_option('display.max_columns', 80)
pd.set_option('display.width', 240)

def find_root() -> Path:
    cands = [Path.cwd()]
    if Path('/kaggle/input').exists():
        cands += sorted(Path('/kaggle/input').glob('*'))
        cands += sorted(Path('/kaggle/input').glob('*/*'))
    for p in cands:
        if (p / 'MANIFEST.sha256').exists() and (p / 'reports').exists():
            return p
    # Dataset may contain one or several archive parts instead of extracted files.
    zips = []
    if Path('/kaggle/input').exists():
        zips = sorted(Path('/kaggle/input').glob('*/*.zip')) + sorted(Path('/kaggle/input').glob('*.zip'))
    if zips:
        dest = Path('/kaggle/working/smc_v4_repro_bundle')
        if not (dest / 'MANIFEST.sha256').exists():
            import zipfile
            for z in zips:
                print('extracting', z, '->', dest)
                with zipfile.ZipFile(z) as zf:
                    zf.extractall(dest)
        if (dest / 'MANIFEST.sha256').exists() and (dest / 'reports').exists():
            return dest
    if Path('/kaggle/input').exists():
        for m in Path('/kaggle/input').rglob('MANIFEST.sha256'):
            if (m.parent / 'reports').exists():
                return m.parent
    print('input tree:', [str(p) for p in list(Path('/kaggle/input').glob('*'))[:20]] if Path('/kaggle/input').exists() else 'no /kaggle/input')
    raise FileNotFoundError('attach opclown1/smc-v4-bybit-repro-20261227 dataset')

ROOT = find_root()
RUN = ROOT / 'reports/e2e/bybit_1m_monthly_v1_frozen'
CMP = ROOT / 'reports/e2e/bybit_1m_monthly_v1'
HOLDOUT_START_MS = 1798156800000  # 2026-12-25T00:00:00Z
print('dataset root:', ROOT)
print('canonical run:', RUN, 'exists=', RUN.exists())
print('previous run:', CMP, 'exists=', CMP.exists())
"""))
    cells.append(_nb_cell("code", """# 1) Verify every bundled file against MANIFEST.sha256
manifest = (ROOT / 'MANIFEST.sha256').read_text().splitlines()
bad, checked = [], 0
for line in manifest:
    if not line.strip() or line.startswith('#'):
        continue
    expected, rel = line.split(None, 1)
    rel = rel.strip().lstrip('*')
    p = ROOT / rel
    checked += 1
    if not p.exists():
        bad.append(('missing', rel))
        continue
    h = hashlib.sha256()
    with open(p, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    if h.hexdigest() != expected:
        bad.append(('sha', rel))
print('files checked:', checked, 'mismatches:', len(bad), bad[:5])
assert not bad, bad[:10]
"""))
    cells.append(_nb_cell("code", """# 2) Protected verdict and aggregate metrics
summary = json.loads((RUN / 'summary.json').read_text())
spec = json.loads((RUN / 'experiment_spec.json').read_text())
gov = json.loads((RUN / 'governance_verdict.json').read_text())
print('overall_verdict:', summary['overall_verdict'])
print('protected policy hash:', spec['protected_policy_hash'])
print('gatekeeper verdict pass:', gov.get('pass'), 'failed_checks:', gov.get('failed_checks'))
print('holdout_used:', spec.get('holdout_used'))

rows = []
for arm in ('b0', 'b1'):
    m = summary[arm]['metrics']
    v = summary[arm]['verdict']
    failed = sorted(k for k, ok in (v.get('checks') or {}).items() if not ok)
    rows.append({
        'arm': arm.upper(), 'trades': int(m['trades']), 'win_rate': round(float(m['win_rate']), 4),
        'gross_pnl': round(float(m['gross_pnl']), 2), 'fees': round(float(m['fees']), 2),
        'funding': round(float(m['funding']), 2), 'net_pnl': round(float(m['net_pnl']), 2),
        'ev_per_trade': round(float(m['net_expectancy']), 4),
        'profit_factor': round(float(m['profit_factor']), 4),
        'max_drawdown_pct': round(float(m['max_drawdown_pct']), 4),
        'sharpe': round(float(m['sharpe']), 4),
        'failed_gates': ','.join(failed) or 'PASS',
    })
display(pd.DataFrame(rows))
"""))
    cells.append(_nb_cell("code", """# 3) Per-slice parameters and monthly performance (36 calendar months)
sp = pd.read_csv(RUN / 'slices/slice_params.csv')
sp = sp.sort_values('slice_month').reset_index(drop=True)
show_cols = ['fold', 'slice_month', 'gate_u_max', 'gate_c_max', 'model_threshold',
             'gate_nested_oos_trades', 'gate_nested_oos_win_rate', 'gate_nested_oos_net_expectancy',
             'b0_trades', 'b0_win_rate', 'b0_net_pnl', 'b0_max_drawdown_pct',
             'b1_trades', 'b1_win_rate', 'b1_net_pnl', 'b1_max_drawdown_pct',
             'model_n_trees', 'model_top1_feature']
show_cols = [c for c in show_cols if c in sp.columns]
display(sp[show_cols])
print('u_max distribution:', sp['gate_u_max'].value_counts().sort_index().to_dict())
print('c_max distribution:', sp['gate_c_max'].value_counts().sort_index().to_dict())
print('model threshold distribution:', sp['model_threshold'].value_counts().sort_index().to_dict())
print('positive B0 months:', int((sp['b0_net_pnl'] > 0).sum()), '/', len(sp))
print('positive B1 weeks/months:', int((sp['b1_net_pnl'] > 0).sum()), '/', len(sp))
print('B0 total net PnL:', round(float(sp['b0_net_pnl'].sum()), 2),
      'B1 total net PnL:', round(float(sp['b1_net_pnl'].sum()), 2))
"""))
    cells.append(_nb_cell("code", """# 4) Trade-level CSV reconciliation (per-slice ledgers are in slices/fold_XX/trades_b0.csv and trades_b1.csv)
t0 = pd.read_csv(RUN / 'trades_b0.csv')
t1 = pd.read_csv(RUN / 'trades_b1.csv')
monthly = pd.read_csv(RUN / 'monthly_slices.csv')
print('B0 trades:', len(t0), 'B1 trades:', len(t1))
print('B0 columns:', list(t0.columns))
print('B0 first 5 trades:')
display(t0[['fold','symbol','direction','entry_ts_ms','entry_px','sl','tp1','tp2','fees','funding','net_pnl','outcome']].head())

for name, df in (('B0', t0), ('B1', t1)):
    acc_err = (df['net_pnl'] - (df['gross_pnl'] - df['fees'] - df['funding'])).abs().max()
    future = max(df[c].max() for c in ('signal_ts_ms', 'entry_ts_ms', 'exit_ts_ms')) >= HOLDOUT_START_MS
    print(name, 'accounting max error:', float(acc_err), 'future timestamp:', bool(future))
    assert acc_err < 1e-4 and not future

key = ['fold', 'symbol', 'signal_ts_ms', 'direction']
k0 = set(map(tuple, t0[key].astype(str).itertuples(index=False, name=None)))
k1 = set(map(tuple, t1[key].astype(str).itertuples(index=False, name=None)))
print('B1 signals not in B0:', len(k1 - k0))
assert not (k1 - k0)
print('B0 outcome distribution:', t0['outcome'].value_counts().to_dict())
print('B1 outcome distribution:', t1['outcome'].value_counts().to_dict())
display(monthly.groupby('arm')[['trades','net_pnl','win_rate']].sum())
"""))
    cells.append(_nb_cell("code", """# 5) No-lookahead / causal nested walk-forward checks
folds = pd.read_csv(RUN / 'folds.csv')
sel = json.loads((RUN / 'selection_validation.json').read_text())
la = pd.read_csv(RUN / 'slices/lookahead_audit.csv')
def ms(x):
    ts = pd.Timestamp(str(x))
    return int((ts.tz_localize('UTC') if ts.tzinfo is None else ts).value // 1_000_000)
bad_order = []
for i, r in folds.iterrows():
    a, b, c, d, e = (ms(r[k]) for k in ('train_end_utc','val_start_utc','val_end_utc','test_start_utc','test_end_utc'))
    if not (a <= b <= c <= d < e) or e > HOLDOUT_START_MS + 1:
        bad_order.append(i)
cut_bad = []
for f in sel['folds']:
    idx = int(f['fold'])
    cutoff = f['window_stats']['selection_cutoff_ms']
    expected = ms(folds.iloc[idx]['test_start_utc']) - 2 * 86400000
    if int(cutoff) != int(expected) or not f['window_stats']['window3_full_coverage']:
        cut_bad.append(idx)
print('folds:', len(folds), 'temporal-order issues:', bad_order, 'cutoff issues:', cut_bad)
print('lookahead audit all pass:', bool(la['no_lookahead'].astype(bool).all()), 'rows:', len(la))
print('selection fallback count:', sel.get('n_fallback'), 'selected:', sel.get('n_selected'))
print('nested DSR:', sel['aggregate_nested_dsr'].get('dsr'), 'nested PBO:', sel['aggregate_nested_pbo'].get('pbo'))
print('outer DSR:', sel['aggregate_outer_dsr'].get('dsr'), 'outer PBO:', sel['aggregate_outer_pbo'].get('pbo'))
assert not bad_order and not cut_bad and bool(la['no_lookahead'].astype(bool).all())
"""))
    cells.append(_nb_cell("code", """# 6) ML model weights for each slice (LightGBM booster text per fold)
models = pd.read_csv(RUN / 'slices/model_weights_summary.csv')
imp = pd.read_csv(RUN / 'slices/model_feature_importance.csv')
print('model summary rows:', len(models), 'importance rows:', len(imp))
display(models[['fold','slice_month','model_n_trees','model_total_nodes','model_total_leaves',
                'model_max_tree_depth','model_top1_feature','model_top1_gain','model_sha256']].head(12)
        if 'model_n_trees' in models.columns else models.head(12))

model_files = sorted((RUN / 'slices').glob('fold_*/model.txt'))
print('model.txt files:', len(model_files), 'total bytes:', sum(p.stat().st_size for p in model_files))
sample = model_files[0].read_text()[:600]
print('--- sample fold_00/model.txt head ---')
print(sample)
# Optional live booster verification if lightgbm is installed in this kernel.
try:
    import lightgbm as lgb
    print('lightgbm:', lgb.__version__)
    b = lgb.Booster(model_file=str(model_files[0]))
    d = b.dump_model()
    print('fold_00 trees:', len(d.get('tree_info') or []), 'features:', len(b.feature_name()))
    top = imp[imp['fold'] == 0].sort_values('gain', ascending=False).head(10) if 'fold' in imp.columns else imp.head(10)
    display(top[['feature','gain','split']] if set(['feature','gain','split']).issubset(top.columns) else top)
except Exception as exc:
    print('lightgbm unavailable; relying on archived feature importance:', type(exc).__name__, exc)
print('model hyperparameters:', summary.get('run_meta', {}).get('config_hash'))
"""))
    cells.append(_nb_cell("code", """# 7) NautilusTrader v2 preflight, V5 parity and production 12h L2/tick replay
pre = json.loads((ROOT / 'reports/nautilus_v2_preflight.json').read_text())
par = json.loads((ROOT / 'reports/nautilus_v5_parity.json').read_text())
prod_dirs = sorted((ROOT / 'reports').glob('nautilus_prod_*'))
prod = json.loads((prod_dirs[-1] / 'report.json').read_text())
print('preflight pass:', pre.get('pass'), 'nautilus:', pre.get('nautilus_version'))
print('V5 parity pass:', par.get('pass'), 'fixtures passed:', sum(1 for x in par.get('fixtures', []) if x.get('pass')),
      '/', len(par.get('fixtures', [])))
print('production replay pass:', prod.get('pass'), 'window:', prod.get('window'))
print('production checks:', prod.get('checks'))
print('reference metrics:', prod.get('reference', {}).get('metrics'))
print('nautilus metrics:', prod.get('metrics'))
"""))
    cells.append(_nb_cell("code", """# 8) Run the full deep validation module directly from the archived source
sys.path.insert(0, str(ROOT / 'source'))
from smc_e2e.repro import validate_bundle
out = Path('/kaggle/working/deep_validation_report.json') if Path('/kaggle/working').exists() else (ROOT / 'repro_validated.json')
rep = validate_bundle(ROOT, out_path=out, skip_gatekeeper=True)
print('deep validation ok:', rep['ok'], 'passed:', rep['n_passed'], '/', rep['n_checks'])
print('failed checks:', rep['failed_checks'])
for c in rep['checks']:
    if not c['ok']:
        print('FAILED', c['id'], c['details'])
assert rep['ok'], rep['failed_checks']
"""))
    cells.append(_nb_cell("markdown", """## Full local reproduction

The archive contains every input needed for the E2E experiment. On a machine with the
protected `/opt/smc-governance` authority mounted, run from the archive root:

```bash
bash repro/reproduce.sh                 # validate hashes + evidence
RUN_E2E=1 bash repro/reproduce.sh       # additionally re-run canonical E2E (~4 min)
```

The E2E config is `source/configs/e2e_bybit.yaml`; environment variables
`BYBIT_DATA_ROOT`, `BYBIT_FUNDING_ROOT`, `BYBIT_EXECUTION_ROOT`, `BYBIT_MARK_ROOT`
relocate all inputs to this archive. The frozen governed lake, 1m OHLCV, 1m mark
and funding files are included byte-for-byte with audit hashes. The full 2-year
tick/L2 raw backfill (~491 GB) is summarized in `data/manifests/tick_l2-manifest.json`
and can be re-fetched with `python -m smc_e2e backfill-tick-l2`; the production
2024-04-02 ticks/L2/depth files are included for the Nautilus replay.
"""))
    nb = {
        "cells": cells,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.10"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(nb, indent=1) + "\n", encoding="utf-8")
    return path


def _build_kaggle_notebook(bundle: Path) -> Path:
    return write_walkforward_notebook(bundle / "repro" / "walkforward_notebook.ipynb")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SMC v4 reproducibility validation / bundle builder")
    sub = parser.add_subparsers(dest="cmd", required=True)
    pv = sub.add_parser("validate")
    pv.add_argument("--bundle-dir", required=True)
    pv.add_argument("--out", default=None)
    pv.add_argument("--run-name", default="bybit_1m_monthly_v1_frozen")
    pv.add_argument("--compare-name", default="bybit_1m_monthly_v1")
    pv.add_argument("--skip-gatekeeper", action="store_true")
    pb = sub.add_parser("build")
    pb.add_argument("--bundle-dir", required=True)
    pb.add_argument("--repo", default=".")
    pb.add_argument("--run-name", default="bybit_1m_monthly_v1_frozen")
    pb.add_argument("--compare-name", default="bybit_1m_monthly_v1")
    pb.add_argument("--include-raw-production-zips", action="store_true",
                    help="also bundle the three ~719 MB public raw production L2 zips")
    args = parser.parse_args(argv)
    if args.cmd == "validate":
        rep = validate_bundle(args.bundle_dir, out_path=args.out, run_name=args.run_name,
                              compare_name=args.compare_name, skip_gatekeeper=args.skip_gatekeeper)
        print(json.dumps({"ok": rep["ok"], "n_checks": rep["n_checks"],
                          "n_passed": rep["n_passed"], "n_failed": rep["n_failed"],
                          "failed_checks": rep["failed_checks"]}, indent=2))
        return 0 if rep["ok"] else 1
    if args.cmd == "build":
        out = build_bundle(args.bundle_dir, repo=args.repo, run_name=args.run_name,
                           compare_name=args.compare_name,
                           include_raw_production_zips=bool(args.include_raw_production_zips))
        print(json.dumps(out, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
