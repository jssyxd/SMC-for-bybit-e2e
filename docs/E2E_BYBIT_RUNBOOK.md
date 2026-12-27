# E2E Bybit runbook

All commands run from the `SMC_v4/` repo root with the research interpreter:

```bash
PY=/home/da/miniconda3/envs/rdagent/bin/python
# (alternative: any Python 3.10+ with pandas numpy pyarrow lightgbm scipy pyyaml pytest)
```

## Quick start

```bash
# 1) data audit: 3 symbols x (15m, 1h, 4h) + funding, direct from parquet with sha256
$PY -m smc_e2e audit-data --config configs/e2e_bybit.yaml

# 2) factor IC/RankIC diagnostic table (time-series IC per symbol, forward horizon 16 bars)
$PY -m smc_e2e factors --config configs/e2e_bybit.yaml --out reports/e2e/factor_ic.csv

# 3) SMC rule baseline backtest over a window (uses config default gate; full E2E tunes per fold)
$PY -m smc_e2e backtest --config configs/e2e_bybit.yaml \
    --start 2023-10-01 --end 2026-12-24 --out reports/e2e/baseline

# 4) full deterministic E2E cycle (data -> panel -> labels -> walk-forward -> gate tuning -> LightGBM -> B0/B1 -> gates -> report)
$PY -m smc_e2e backfill-data --start 2021-12-21 --end 2026-12-25 --workers 9 --part-workers 8
$PY -m smc_e2e e2e --config configs/e2e_bybit.yaml --out reports/e2e/bybit_1m_v1

# 5) Bybit instrument mapping/specs (no network)
$PY -m smc_e2e bybit-specs --config configs/e2e_bybit.yaml

# 6) protected Gatekeeper (read-only info / verify existing run)
python3 /opt/smc-governance/gatekeeper.py info
python3 /opt/smc-governance/gatekeeper.py verify-run \
    --run-dir reports/e2e/bybit_1m_v1 --out reports/e2e/bybit_1m_v1/governance_verdict.json

# 7) next-stage 1m sample staging (must stay before holdout 2026-12-25; currently 2026-12-20..24)
$PY -m smc_e2e fetch-1m --start 2026-12-20 --end 2026-12-24 --sleep 0.05

# 8) NautilusTrader v2 Bybit preflight + full V5 parity fixtures (isolated Python 3.14 env)
/home/da/.venvs/nautilus-v2/bin/python smc_e2e/parity/nautilus_v2_preflight.py \
    --out reports/nautilus_v2_preflight.json
/home/da/.venvs/nautilus-v2/bin/python smc_e2e/parity/nautilus_v5_parity.py \
    --out reports/nautilus_v5_parity.json

# 9) 2-year full-history tick/L2 archive backfill (research-guarded; 2024-12-01..2026-12-25)
$PY -m smc_e2e backfill-tick-l2 --start 2024-12-01 --end 2026-12-25 \
    --symbols BTCUSDT ETHUSDT BNBUSDT --kinds ticks --workers 3
$PY -m smc_e2e backfill-tick-l2 --start 2024-12-01 --end 2026-12-25 \
    --symbols BTCUSDT ETHUSDT BNBUSDT --kinds l2 --l2-raw-only --workers 12
$PY -m smc_e2e audit-tick-l2
# production proof slice: parsed full-delta ob500 L2 + top-20@1s depth snapshots
$PY -m smc_e2e backfill-tick-l2 --start 2024-04-02T07:00:00 --end 2024-04-02T19:00:00 \
    --symbols BTCUSDT ETHUSDT BNBUSDT --kinds l2 --workers 3 --keep-raw

# 10) production Nautilus BacktestNode prepare + run (rdagent prep; nautilus 3.14 run)
$PY -m smc_e2e.parity.nautilus_prod_prep --config configs/e2e_bybit.yaml \
    --start 2024-04-02T07:00:00 --end 2024-04-02T19:00:00 \
    --e2e-run reports/e2e/bybit_1m_monthly_v1 \
    --out reports/nautilus_prod_2024-04-02T07_19
/home/da/.venvs/nautilus-v2/bin/python smc_e2e/parity/nautilus_prod_backtest.py \
    --prep reports/nautilus_prod_2024-04-02T07_19 \
    --out reports/nautilus_prod_2024-04-02T07_19/report.json \
    --catalog data_staging/nautilus_catalog_2024-04-02T07_19 --rebuild-catalog

# 11) per-slice params, trades CSV, LightGBM weights + Kaggle-style notebook
$PY -m smc_e2e.export_slices --run-dir reports/e2e/bybit_1m_monthly_v1

# 12) tests (75 pytest tests, synthetic lakes, no network)
$PY -m pytest tests -q
```

## Configs

| File | `baseline_id` (provenance) | Default `u_max / c_max` | Notes |
|---|---|---|---|
| `configs/e2e_bybit.yaml` | `v4_1_frozen` | 0.30 / 0.30 | default; values are fallback defaults only; monthly slices |
| `configs/e2e_bybit_v4_logrun.yaml` | `v4_log_run` | 0.35 / 0.40 | legacy provenance (0.35/0.40); same monthly nested tuning |

Both use the same frozen geometry (EMA 20/50/96, ATR 14/50, vol SMA 20, pullback
0.50×ATR, limit entry 0.20×ATR, SL `max(1.5×ATR, 0.5%)`, TP1 1.5R limit maker
30%, TP2 2.0R market taker 70%, TP1 fallback at TP1 on first pullback after
trading beyond TP1 without TP2, original SL stays / no breakeven, pending 3
bars), 3 symbols, Bybit linear perps, maker 2.0 bps / taker 5.5 bps, funding
included, max 3 concurrent, 1% risk, 3-loss / 48-bar per-symbol cooldown.

**Non-frozen gate parameters:** `u_max` / `c_max` are selected per natural-month
slice from training-only nested lookback windows (matured labels, grid
`u_max ∈ {0.20..0.45}` × `c_max ∈ {0.15..0.35}`, objective `net_lcb`, min 20
trades): window1 `[T-32d,T-2d)` weight 1.0, window2 `[T-93d,T-33d)` weight 0.5,
window3 `[T-730d,T-2d)` weight 0.2 (additive where overlapping).  Recent 2 days
are excluded from all windows and labels must mature before `T-2d`.  Each
calendar month inside a window is split into IS (UTC day 1–15) and OOS
(16–month-end): selection uses weighted IS rows only; OOS half-month rows feed
nested validation and DSR/PBO diagnostics.  The outer test month never enters
selection.  Protected `gate_tuning` values and Gate/risk/cost/holdout policy
blocks are unchanged.  Disable with `gate_tuning.enabled: false` to use
configured defaults.  `max_belief_min=0.50` remains fixed.

Key environment overrides: `BYBIT_DATA_ROOT`, `BYBIT_FUNDING_ROOT`.
For Bybit demo/mainnet order placement the client reads
`BYBIT_DEMO_API_KEY` / `BYBIT_DEMO_API_SECRET` (demo) or `BYBIT_API_KEY` /
`BYBIT_API_SECRET` (mainnet, blocked unless `E2E_ALLOW_BYBIT_LIVE=1`), and
defaults to `demo=True, dry_run=True` (no network writes).  Order payload
helpers cover V5: `tp1_limit` (reduce-only LIMIT), `tp2_market` (reduce-only
MARKET), `stop_loss_market(..., trigger_price=...)` and
`tp1_fallback_stop_market` (reduce-only stop-market with triggerPrice /
triggerDirection).

## Data snapshot (verified 2026-12-26)

Root: `/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/bybit_perpetuals`
Funding: `.../crypto/funding_rate_bybit`

| Symbol | TF | Rows | First UTC | Last close UTC | Gaps / dups / OHLC violations |
|---|---|---:|---|---|---|---|
| BTC/ETH/BNB | 15m | 175,493 | 2021-12-21 19:30 | 2026-12-23 20:45 | 0 / 0 / 0 |
| BTC/ETH/BNB | 1h | 43,843 | 2021-12-21 20:00 | 2026-12-22 15:00 | 0 / 0 / 0 |
| BTC/ETH/BNB | 4h | 10,960 | 2021-12-21 20:00 | 2026-12-22 12:00 | 0 / 0 / 0 |
| Funding BTC/ETH/BNB | 8h | 5,490 | 2021-12-21 00:00 | 2026-12-24 16:00 | 0 / 0 / 0 |

Caveats: `timestamp` is bar **open** UTC ms; `close_ms = timestamp + tf_ms`.
The lake's on-disk `manifest.json` / `audit_report` / `defects.json` are stale
(2026-12-21 snapshot), so `smc_e2e audit-data` revalidates the parquet/funding
files directly and records sha256 per file.  30m exists but is unused and ends
2026-12-21.  SOL exists in the lake but is rejected from the universe.  Full
1m/mark/funding research staging now exists (`data_staging/bybit_1m`,
`bybit_mark`, `bybit_funding`, 2021-12-21..2026-12-25, audited).  Two-year
tick/L2 research staging covers **2024-12-01..2026-12-25** (754 UTC days × 3
symbols, holdout-guarded): complete raw L2 `ob500`/`ob200` zips retained
(`--l2-raw-only`, direct final-path streaming, sha256 + structural snapshot
audit) and daily per-trade tick parquet with audits:
**2,262 raw L2 files / 389.17 GB**, **2,262 daily tick files / 3,197,336,417
trades** (plus 9 legacy 2024-04 tick files), unified manifest
**4,536 files / 3,305,311,058 rows / 491.06 GB / `all_ok=true`**
(`data_staging/tick_l2-manifest.json` / `reports/tick_l2_manifest.json`).
BTCUSDT 2025-11-27 had 2 exact duplicate vendor trade rows; they were
deduplicated and recorded in the audit (`duplicate_exec_ids=0` after repair;
all other days 0 duplicates).  The production slice additionally has parsed full-delta
L2 + top-20@1s depth snapshots for 2024-04-02 07:00–19:00 UTC (99,096,814 delta
rows, 1,280,206 events, 123,307 depth snapshots) alongside raw full-day zips,
plus 2024-04-01..04 per-trade ticks (8,877,827 rows).  For storage/CPU reasons
the 2-year L2 history is retained as complete raw zips (parsed delta parquet is
produced for the production slice / on demand via `backfill_l2_day`).

## Outputs of an E2E run (`reports/e2e/<run>/`)

| File | Content |
|---|---|
| `config.json` | full config + canonical `config_hash` (data roots excluded; recorded in audit) |
| `data_audit.json` | per-file row counts, ranges, gaps, invariant counters, sha256 |
| `panel_manifest.json` | feature names (58), rows per symbol, range, config hash |
| `factor_ic.csv` | factor, n_obs, IC, RankIC, IC-IR, positive ratio, t-stat (diagnostic) |
| `candidate_summary.json` | envelope/default-gate/filled/valid counts, win rate, mean net R, funding/feature completeness |
| `gate_tuning.csv` | per-fold grid rows: u_max, c_max, IS/OOS trades, weighted net_lcb, nested OOS net PnL/win/DD, eligible |
| `selection_validation.json` | monthly nested selection windows/weights, per-fold IS/OOS counts, nested OOS metrics, per-fold & aggregate DSR/PBO diagnostics |
| `selection_trial_matrix.csv` | fold × grid nested OOS mean net_r trial matrix used for aggregate nested DSR/PBO |
| `selection_outer_trial_matrix.csv` | fold × grid outer test-month mean net_r per trial (post-selection diagnostic; never used for selection) |
| `monthly_slices.csv` | rolling natural-month slice metrics per arm: net PnL after fees/funding, win rate, max drawdown |
| `folds.csv` / `folds` in summary | per-fold windows, selected gate, train/val/test counts, status, threshold, validation metrics, partial flag |
| `trades_b0.csv`, `trades_b1.csv` | OOS rounds for rule (B0, per-fold gate) and model-gated arm (B1) |
| `summary.json` | full metrics, verdict, fold stats, gate tuning, attribution, run meta |
| `slices/slice_params.csv`, `slices/slice_params.json` | one row/object per natural-month slice: gate `u_max/c_max`, model threshold/hyperparameters, selection validation stats, per-slice B0/B1 metrics |
| `slices/fold_XX/trades_b0.csv`, `trades_b1.csv` | per-slice trade ledger CSV (entry/exit timestamps, prices, SL/TP, size, fees, funding, net PnL, R, outcome, legs) |
| `slices/fold_XX/model.txt`, `metadata.json`, `manifest.json`, `model_params.json`, `model_feature_importance.csv` | frozen LightGBM booster weights for the slice, registry metadata/manifest, hyperparameters, tree/leaf weight stats and per-feature gain/split importance |
| `slices/model_weights_summary.csv`, `model_feature_importance.csv` | cross-slice model weight/tree topology/top-feature summary and long-form feature importance |
| `slices/lookahead_audit.csv` | per-slice train/val/test ordering, label maturity, `T-2d` exclusion and purge/embargo checks |
| `slices/all_trades_b0.csv`, `all_trades_b1.csv`, `monthly_slice_metrics.csv`, `slice_manifest.json` | concatenated trade ledgers, deduplicated monthly metrics and artifact manifest |
| `walkforward_slices_kaggle.ipynb` | Kaggle-style notebook with per-slice parameter/performance tables, model-weight inspection and trade-ledger reconciliation code |
| `report.md` | human-readable report (metrics, folds, gates, attribution, caveats) |
| `registry/fold_XX/` | immutable fold model artifacts + sha256 manifest (manual activation only) |
| `manifest.json` | sha256 manifest of the run outputs (models/, registry/, trades_*.csv are kept locally and gitignored; the committed manifest still describes the full local run directory) |
| `../ledger.jsonl` | append-only experiment ledger (config hash, fold gate params, verdict, key metrics) |

## Measured E2E results (2026-12-27, 36 natural-month slices)

Protocol: walk-forward `train 18m / val 3m / test 1m / step 1m`, start
2022-04-01, end 2026-12-24 (last fold partial), continuous OOS
2024-01-01..2026-12-24 (36 natural months), label maturity cutoff
`outcome_close_ms <= boundary - (purge 4 + embargo 4) * 15m`.  Per-month
`u_max/c_max` selected using monthly nested training-only windows ending
`T-2d` (window1 `[T-32d,T-2d)` w=1.0, window2 `[T-93d,T-33d)` w=0.5, window3
`[T-730d,T-2d)` w=0.2 additive overlap; each calendar month split UTC day
1–15 IS / 16–month-end OOS; outer test month never used for selection).
LightGBM threshold selected on validation only; V5 exits with fallback
adverse-gap at open.

Runs: `reports/e2e/bybit_1m_monthly_v1` and
`reports/e2e/bybit_1m_monthly_v4_logrun` (1m execution, both
`governance_verdict.json` PASS, identical metrics; 36/36 folds selected, 0
fallback; gate selections u∈{0.20:3, 0.25:15, 0.30:18}, c∈{0.30:5, 0.35:31}).

| Metric | B0 rule (monthly gate) | B1 LightGBM meta-label |
|---|---:|---:|
| Trades | 10,730 | 1,871 |
| Win rate | 40.13% | 41.37% |
| Gross PnL | +18,831.35 | +58,344.46 |
| Fees | −116,887.99 | −124,340.59 |
| Funding | −1,888.00 | −2,423.73 |
| Net PnL | −99,944.64 | −68,419.85 |
| Net EV / trade (USDT) | −9.31 | −36.57 |
| PF | 0.861 | 0.905 |
| Max DD (fraction) | 99.95% | 80.24% |
| Bootstrap LCB (block 5) | −13.71 | −71.29 |
| Month-cluster LCB | −14.81 | −85.50 |
| Sharpe | −1.99 | −1.40 |
| Avg R | −0.1033 | −0.0748 |
| Positive months | 5 / 36 | 14 / 35 active |
| Gate verdict | — | **REJECT** (7 failed checks) |

B1 failed checks: `net_expectancy_positive`, `profit_factor`,
`max_drawdown_pct`, `bootstrap_net_lcb`, `bootstrap_month_lcb`, `sharpe`,
`positive_fold_ratio`.  0 funding/feature incomplete.  Monthly slice
worst/best: B0 2024-02 −32,074.79 / 2024-08 +8,597.26; B1 2025-09
−31,735.09 / 2024-08 +11,567.76.  B1 exit attribution: STOP_LOSS
−719,074.74, TP1_FALLBACK +504,605.92, TP2 +146,048.97.

DSR/PBO diagnostics (`selection_validation.json`): nested active-trial DSR 0.0
(observed SR 0.928 vs benchmark 5.927; 27/30 active) and PBO 0.0; outer
test-month active-trial DSR ≈0 (observed SR −0.018 vs benchmark 0.748; 24/30
active) and PBO 0.5714.  Both baselines agree with the prior independent
58-month Bybit research (NO-GO, OOS net EV negative after fees/funding).  The
E2E pipeline is functional and honest; it does not claim alpha.  Historical
1m 13×3m (`bybit_1m_v1` / `bybit_1m_v4_logrun`), 15m (`bybit_v1_v5_gov` /
`bybit_v4_logrun_v5_gov`), 50/50+breakeven and pre-fallback-gap-fix reports
are retained as history.

## Verification performed

- `$PY -m pytest tests -q` → **75 passed** (config incl. non-frozen gate/V5
  geometry, data audit/invariants, SMC feature formulas/ready parity,
  future-mutation causality, V5 labels TP1 limit/TP2 market/SL/fallback/no
  breakeven/no-same-bar-entry/funding/timeout, maturity/purge, simulator
  costs/funding/fallback/gate_fn/boundary close, risk cooldown/daily halt/
  sizing, walk-forward folds, metrics/gates fail-closed, meta-label training/
  threshold/save-load, registry tamper/activation, Bybit payload/signing/
  dry-run/live guard incl. TP1 limit / TP2 market / stop-market trigger,
  synthetic end-to-end pipeline smoke + fail-closed bad data, governance
  holdout/spec/tamper tests, 1m pagination/guard, tick snapshot/archive guard,
  full trade-tick/L2 archive parse/audit/depth tests).
- `$PY -m smc_e2e audit-data --config configs/e2e_bybit.yaml` → PASS.
- `$PY -m smc_e2e e2e --config configs/e2e_bybit.yaml --out reports/e2e/bybit_1m_monthly_v1`
  → completed (236.2 s), verdict REJECT, Gatekeeper `governance_verdict.json` PASS.
- `$PY -m smc_e2e e2e --config configs/e2e_bybit_v4_logrun.yaml --out reports/e2e/bybit_1m_monthly_v4_logrun`
  → completed (238.3 s), identical metrics, verdict REJECT, Gatekeeper
  `governance_verdict.json` PASS.
- `$PY -m smc_e2e bybit-specs` → prints `BTCUSDT-LINEAR.BYBIT` etc. and specs.
- `python3 /opt/smc-governance/gatekeeper.py verify-run --run-dir reports/e2e/bybit_1m_monthly_v1`
  → PASS (independent recomputation; verdict REJECT preserved).
- `$PY -m smc_e2e backfill-data ...` → 1m/mark 2,635,200 rows/symbol each,
  funding 5,490/symbol; manifest 9 files all ok (`reports/bybit_data_manifest.json`).
- `/home/da/.venvs/nautilus-v2/bin/python smc_e2e/parity/nautilus_v2_preflight.py`
  and `nautilus_v5_parity.py` → PASS (v2 2.0.0rc12; 10 fixtures + version pin = 11/11 checks).
- `$PY -m smc_e2e.repro build --bundle-dir <dir>` and
  `$PY -m smc_e2e.repro validate --bundle-dir <dir>` → 61/61 checks PASS;
  frozen run `reports/e2e/bybit_1m_monthly_v1_frozen` matches original run
  metrics, trades, folds and model weights byte-for-byte; Gatekeeper `verify-run`
  on the frozen run PASS; holdout untouched.
- `$PY -m smc_e2e audit-tick-l2` → PASS: **4,536 files / 3,305,311,058 rows /
  491,062,147,043 bytes** (`all_ok=true`): 2,271 tick files (2,262 range days
  3,197,336,417 rows + 9 legacy 2024-04 files 8,877,827 rows), 2,262 raw L2
  files 389.17GB and 3 parsed production L2 files 99,096,814 rows / 1,280,206
  events / 123,307 depth snapshots; `reports/tick_l2_manifest.json`.
- `$PY -m smc_e2e.export_slices --run-dir reports/e2e/bybit_1m_monthly_v1` →
  36 monthly slices, 10,730 B0 / 1,871 B1 trade rows, 36 per-slice LightGBM
  `model.txt` (150 trees each), `lookahead_ok=true` (0 failed folds), notebook
  `reports/e2e/bybit_1m_monthly_v1/walkforward_slices_kaggle.ipynb`.
- Production Nautilus BacktestNode run
  (`reports/nautilus_prod_2024-04-02T07_19/report.json`) → PASS: 15 rounds,
  win 46.67%, net +978.02, EV +65.20, PF 1.141, maxDD 4.65%, 664 fills
  (partial fills included), account PnL matches rounds; Python 1m reference
  16 rounds / net +1,000.68 / EV +62.54 / PF 1.146 / maxDD 3.55%, funding
  exactly matches (−48.55765).  Single-slice proof; no alpha claim.

**Governance / holdout**: every `run_e2e` writes `experiment_spec.json`, runs
Gatekeeper preflight, and after writing the manifest runs Gatekeeper
`verify-run` (writes `governance_verdict.json`; raises if rejected). Research
windows must end at/before `2026-12-25T00:00:00Z`; the sealed holdout is
`[2026-12-25T00:00:00Z, 2027-12-25T00:00:00Z)` with max 1 evaluation and no
unlock file issued. Do not modify `/opt/smc-governance`; see
`docs/E2E_NEXT_STAGE_SPEC.md`.

## Safety

- Research only; no exchange orders are placed by the E2E pipeline.  The
  execution seam defaults to Bybit demo + dry-run; mainnet live requires
  `E2E_ALLOW_BYBIT_LIVE=1` explicitly and credentials are never stored in the
  repo.  Registry activation is manual only.
- Legacy OKX deployment files (`strategy/`, `v5/`, `deploy/`, `dashboard/`)
  are untouched; see the original README sections below for historical
  context.
