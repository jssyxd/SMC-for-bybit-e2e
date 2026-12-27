# Changelog

All notable changes to this project are documented here.
 Format: [Keep a Changelog](https://keepachangelog.com/), versioning: SemVer.

## [e2e-bybit-0.2.6] — 2026-12-27

### Added
- `smc_e2e/repro.py` (`python -m smc_e2e.repro build|validate`): self-contained
  Kaggle-ready reproduction archive builder, SHA-256 `MANIFEST.sha256`
  verification, and 61-check deep validation covering frozen governed lake /
  1m / mark / funding hashes and row counts, holdout cutoff, full 2-year
  tick/L2 manifest and production file hashes, trade-ledger accounting
  (`net = gross - fees - funding`), monthly-slice and per-slice CSV
  reconciliation, exact `T-2d` selection cutoff, nested IS/OOS window weights,
  independent DSR/PBO recomputation, 36 LightGBM booster hashes/150-tree/
  58-feature checks, frozen-vs-original byte parity, Nautilus
  preflight/parity/production reports, and governance policy snapshot.
- Standalone dataset-path-aware Kaggle notebook (`repro/walkforward_notebook.ipynb`)
  plus `repro/reproduce.sh` and `dataset-metadata.json`.
- Environment overrides `BYBIT_EXECUTION_ROOT` / `BYBIT_MARK_ROOT` in
  `smc_e2e/config.py`; holdout checks in `audit_universe`;
  `tests/test_repro.py` (4 tests; 75 total).

### Verification & archive
- Frozen governed lake snapshot `data_staging/frozen_governed_lake_20261226/`
  (9 parquet files; truncating refreshed BTC/ETH 15m back to 175,493 rows
  restored original audit hashes byte-for-byte).
- Re-ran monthly E2E on frozen snapshot (`reports/e2e/bybit_1m_monthly_v1_frozen`):
  36 slices, B0 10,730 trades / net −99,944.64, B1 1,871 trades / net −68,419.85;
  metrics, trade CSVs, fold decisions and 36 LightGBM model files are
  byte-identical to `reports/e2e/bybit_1m_monthly_v1`.
- Gatekeeper `verify-run` on frozen run: **PASS** (`failed_checks=[]`);
  holdout untouched; no protected policy change.
- Deep validation: **61/61 checks PASS** (`reports/deep_validation_report.json`).
- Kaggle private archive `opclown1/smc-v4-bybit-repro-20261227` and notebook
  `opclown1/smc-v4-bybit-repro` (2.1 GiB bundle: code snapshot, governed lake,
  1m/mark/funding, 36 slices with per-slice trade CSVs and LightGBM weights,
  production 2024-04-02 tick/L2/depth/raw zips, Nautilus reports,
  `MANIFEST.sha256`; full 2-year 491 GB tick/L2 remains manifest-audited).
- Corrected Nautilus V5 parity wording: **10 fixtures + version pin = 11/11 checks**
  (not 11 fixtures).

## [e2e-bybit-0.2.5] — 2026-12-27

### Added
- `backfill-tick-l2 --l2-raw-only`: complete raw Bybit L2 archive retention
  mode (`ob500` through 2025-08-20, `ob200` from 2025-08-21) with direct
  final-path streaming (atomic same-dir `.tmp`), structural ZIP/snapshot
  validation, sha256 audit, holdout guard and first-class raw entries in
  `tick_l2-manifest.json` (`l2_parsed` / `l2_raw` / `raw_archive_bytes`).
- Two-year research backfill range `2024-12-01..2026-12-25` (754 UTC days,
  BTCUSDT/ETHUSDT/BNBUSDT): complete raw L2 archives retained per day/symbol
  and daily per-trade tick parquet; resumable by day and audited.
- Fast trade-tick path: pyarrow gzip CSV reader (one thread per worker to
  avoid oversubscription), canonical Arrow table, chronological-order
  preservation when already sorted, and
  direct table-based audit without re-reading parquet; pure-Python parser
  remains as fallback for malformed/legacy inputs.
- `smc_e2e/export_slices.py` (`python -m smc_e2e.export_slices --run-dir ...`):
  per-natural-month slice export with `slice_params.csv` / `.json` (gate
  `u_max/c_max`, model threshold/hyperparameters, nested selection stats,
  B0/B1 metrics), `slices/fold_XX/trades_b0.csv` + `trades_b1.csv`, frozen
  LightGBM `model.txt` + metadata/manifest + `model_params.json` + per-fold
  feature importance, `model_weights_summary.csv`, `model_feature_importance.csv`,
  `lookahead_audit.csv`, `all_trades_b0/b1.csv`, `slice_manifest.json`, and a
  Kaggle-style `walkforward_slices_kaggle.ipynb` notebook.
- Tests: raw-only L2 backfill / manifest, fast-vs-reference trade parser parity,
  exact-duplicate vendor row dedupe, exporter + notebook generation
  (71 pytest tests total).

### Data & measured results
- Two-year L2/tick backfill (`2024-12-01..2026-12-25`, 754 UTC days ×
  BTCUSDT/ETHUSDT/BNBUSDT): final manifest `all_ok=true`, **4,536 files /
  3,305,311,058 rows / 491,062,147,043 bytes**: 2,262 complete raw L2 files
  (ob500/ob200, **389,165,662,840 bytes**; BTC 186.30 GB / ETH 177.02 GB /
  BNB 25.84 GB), 2,271 per-trade tick files (**3,206,214,244 rows**, including
  9 legacy 2024-04 files; range 2024-12-01..2026-12-24 has **3,197,336,417
  rows**; 101.55 GB parquet), and 3 parsed production L2 files (99,096,814
  rows).  BTCUSDT 2025-11-27 had 2 exact duplicate vendor trade rows removed
  and audited (`raw_duplicate_exec_ids=2`, `duplicate_exec_ids_dropped=2`);
  every other day 0 duplicates/nonmonotonic.  `audit-tick-l2` PASS;
  `reports/tick_l2_manifest.json`.  The 2024-04-02 12h production slice retains
  parsed full-delta L2 + top-20@1s depth snapshots alongside raw full-day zips.
- Slice exports (`reports/e2e/bybit_1m_monthly_v1/slices/`): 36 monthly slices
  `2024-01..2026-12`, B0 10,730 trades / B1 1,871 trades, each with its own
  `model.txt` (150 LightGBM trees, 58 features), per-slice trade CSVs,
  parameter CSV/JSON and weight/feature-importance summaries; `lookahead_ok=true`
  for all 36 slices (train_end <= val_start <= test_start, recent-2-day
  exclusion, label maturity).

## [e2e-bybit-0.2.4] — 2026-12-27

### Added
- `smc_e2e/data/bybit_tick_l2.py` + CLI `backfill-tick-l2` / `audit-tick-l2`:
  resumable per-day/UTC-slice backfill of Bybit public per-trade ticks
  (`public.bybit.com/trading`) and L2 order-book archives
  (`quote-saver.bycsi.com/orderbook/linear`, ob500 through 2025-08-20 and ob200
  from 2025-08-21).  L2 parquet is the complete long-format delta stream
  (`event_id, ts_ms, raw_ts_ms, is_snapshot, update_id, seq, side, action,
  price, size`), plus derived top-20 depth snapshots at 1s
  (`..._l2_depth20_1000ms.parquet`) and optional raw zip retention.  Holdout
  guards, atomic parts, audits and `tick_l2-manifest.json` included.
- `smc_e2e/parity/nautilus_prod_prep.py`: causal 15m SMC v4 B0 signals for a
  production window using the selected monthly nested gate, exact V5 levels,
  plus 1m Python reference trades/metrics.
- `smc_e2e/parity/nautilus_prod_backtest.py`: builds a `ParquetDataCatalog`
  from 1m bars + mark + funding + per-trade ticks + L2 depth snapshots and runs
  `BacktestNode`/`BacktestRunConfig` with a V5 lifecycle strategy
  (`bar_execution=False`, `trade_execution=True`, L2 book), partial-fill
  handling, TP1 fallback (managed L2 book guard), funding callback and shared
  risk engine.  Production report includes Nautilus account PnL reconciliation
  and reference comparison.
- Isolated Nautilus venv `/home/da/.venvs/nautilus-v2` gained `pyarrow==27.0.0`
  for staging parquet parsing; `nautilus_trader==2.0.0rc12` remains pinned.

### Data & measured results
- Full tick-trade backfill (research window subset, 2024-04-01..2024-04-04):
  9 daily files (BTC/ETH/BNB × 3 days), **8,877,827 trades**, 0 duplicate
  exec_ids, all audits OK.  L2 production slice 2024-04-02 07:00–19:00 UTC:
  3 symbols, **99,096,814 delta rows / 1,280,206 events** (ob500), 123,307
  derived top-20@1s depth snapshots; raw full-day zips retained (~719 MB);
  manifest 12 files all OK / ~108M rows.  Full available L2 range
  (2023-01-18..2026-12-24) is ~666 GB compressed for 3 symbols before tick
  trades (~203 GB), exceeding free CIFS capacity; the command supports
  resumable full-range execution when storage is available.
- Nautilus production run (`reports/nautilus_prod_2024-04-02T07_19/report.json`):
  12h window, 38 signals, 2,206,609 trade ticks, 123,307 depth snapshots,
  15 rounds; win 46.67%, gross +1,802.53, fees 873.07, funding −48.56, net
  **+978.02**, EV +65.20, PF 1.141, maxDD 4.65%; 664 fills incl. partial
  fills; outcomes 6 SL / 4 TP1_FALLBACK / 3 TP2 / 2 END_OF_WINDOW; account
  PnL reconciles exactly.  1m Python reference same window: 16 trades,
  win 43.75%, net +1,000.68, EV +62.54, PF 1.146, maxDD 3.55%; funding
  exactly matches (−48.55765).  Single-slice sample; no alpha claim.

## [e2e-bybit-0.2.3] — 2026-12-27

### Added
- Monthly rolling slices (`test_months=1`, `step_months=1`, 36 natural months
  2024-01..2026-12) with per-month `u_max/c_max` selection and monthly slice
  secondary validation (`net_pnl`, `win_rate`, `max_drawdown`).
- `smc_e2e/selection_validation.py`: nested monthly IS/OOS selection with
  training-only lookback windows ending at `T-2d` (2 recent days excluded):
  window1 `[T-32d,T-2d)` weight 1.0, window2 `[T-93d,T-33d)` weight 0.5,
  window3 `[T-730d,T-2d)` weight 0.2 (additive overlap); each calendar month
  split into UTC day 1–15 IS and 16–month-end OOS; labels must mature before
  `T-2d`; outer test month never enters selection.
- `smc_e2e/evaluation/overfitting.py`: PSR, Deflated Sharpe Ratio (DSR,
  trial-count deflated), and PBO/CSCV diagnostics with deterministic seeds;
  inactive all-zero (no-trade) trials are excluded from DSR/PBO while total
  grid trial count is reported.
- E2E artifacts `selection_validation.json`, `selection_trial_matrix.csv`,
  `selection_outer_trial_matrix.csv`, `monthly_slices.csv`; `gate_tuning.csv`
  now includes IS/OOS/nested metrics per grid point.
- `selection_validation` config block (separate from protected `gate_tuning`);
  Gate/risk/cost/holdout policy blocks untouched; Gatekeeper still rejects any
  drift in protected policy.

### Changed
- `configs/e2e_bybit*.yaml`: monthly walk-forward (`test_months=1`,
  `step_months=1`) and `start=2022-04-01` so first test month 2024-01 has a full
  `T-730d` lookback from the 2021-12-21 research data start.
- Selection validation reports per-fold and aggregate nested/outer DSR/PBO;
  DSR/PBO are research diagnostics, not new protected Gate thresholds.

### Tests
- Added `tests/test_selection_validation.py` (window weights + 2-day exclusion,
  future/immature label refusal, half-month IS/OOS boundary, fallback,
  DSR/PSR bounds/determinism, PBO/CSCV, monthly slice metrics).

## [e2e-bybit-0.2.2] — 2026-12-27

### Added
- Full research backfill `smc_e2e/data/bybit_backfill.py` + CLI
  `backfill-data`: resumable monthly parts, parallel workers, rate-limit retry,
  thread-local sessions; 1m kline / 1m mark / funding with global
  `data_staging/data-manifest.json`.
- Full data (2021-12-21..2026-12-25): BTC/ETH/BNB each 2,635,200 1m OHLCV,
  2,635,200 mark, 5,490 funding; 0 gaps/dups; 9 files all ok; audit evidence
  `reports/bybit_data_manifest.json`, `reports/bybit_full_backfill_audit.json`.
- 1m execution integration in labels/simulator/backtest/pipeline:
  `execution_timeframe` config, 1m entry/exit/funding path, per-symbol funding
  cadence, 1m mark close funding; `tests/test_1m_integration.py`.
- NautilusTrader v2 full V5 parity harness `smc_e2e/parity/nautilus_v5_parity.py`:
  11 deterministic 1m fixtures vs Python 1m label reference; 11/11 PASS
  (`reports/nautilus_v5_parity.json`).
- Gatekeeper data audit verifies 1m/mark execution hashes/coverage/holdout;
  config hash includes execution/mark roots.

### Changed
- `configs/e2e_bybit.yaml` and `e2e_bybit_v4_logrun.yaml`: `execution_timeframe: 1m`,
  funding/execution/mark roots point to `data_staging/`.
- 1m E2E results: B0 9,979 trades, win 39.83%, net −99,963.52, EV −10.02,
  PF 0.839; B1 1,864 trades, win 42.11%, net −60,992.98, EV −32.72, PF 0.902;
  B1 gate REJECT; Gatekeeper PASS (`reports/e2e/bybit_1m_v1`).

### Fixed
- Mark-price vendor OHLC envelope anomaly in BNBUSDT 2022-05 preserved raw and
  recorded in audit; mark close is authoritative for funding/triggers.

## [e2e-bybit-0.2.1] — 2026-12-27

### Added
- Protected governance `/opt/smc-governance`: root-owned immutable policy/v1
  (`costs`, `risk`, `gates`, `universe`, `holdout`), `LOCK.json`, standalone
  stdlib `gatekeeper.py`, append-only `state/audit.jsonl`, root-only
  `state/holdout_vault`.
- `smc_e2e/governance.py`: fail-closed Gatekeeper client + ExperimentSpec
  generation + holdout cutoff guard; `run_e2e` preflight `verify-spec` and
  post-run `verify-run`; independent Gatekeeper recomputes metrics/gates from
  `trades_*.csv`, checks manifest/config/data sha256, protected config blocks,
  frozen strategy, fold gates, holdout bounds, required columns and funding.
- Locked holdout `H1_2026-12-25_2027-12-24` half-open
  `[2026-12-25, 2027-12-25)`; max 1 evaluation; root-owned unlock required;
  research data hard-trimmed at cutoff; no unlock created.
- `smc_e2e/data/bybit_next.py` + CLI `fetch-1m` / `tick-archive`: 1m kline
  downloader/auditor, recent-trade snapshot guard, public archive tick day
  loader/auditor; real sample 3×5,760 1m bars 2026-12-20..2026-12-24 (0 gaps).
- NautilusTrader v2 isolated env `/home/da/.venvs/nautilus-v2`
  (`nautilus_trader==2.0.0rc12`, Python 3.14.4) and
  `smc_e2e/parity/nautilus_v2_preflight.py`: real BacktestEngine limit-maker /
  market-taker fill + fee checks for BTC/ETH/BNB pass
  (`reports/nautilus_v2_preflight.json`).
- `docs/E2E_NEXT_STAGE_SPEC.md`, round-4 agent reports.

### Fixed
- TP1 fallback adverse-gap fills at open (labels + simulator) instead of
  optimistically at TP1; regression tests added.
- Holdout end boundary includes 2027-12-24; holdout_evaluation no longer fails
  on research `data_before_holdout`; max_evaluations enforced via audit
  counter; funding_complete missing/unparsable is fail-closed; 1m `(start,end]`
  pagination, forming-bar exclusion, coverage check and invalid-output
  fail-closed.
- `.gitignore` data_staging/; tests 51 passed.
- New Gatekeeper-integrated runs `reports/e2e/bybit_v1_v5_gov` /
  `bybit_v4_logrun_v5_gov` (both `governance_verdict.json` PASS): B0 9,805
  trades, WR 39.99%, net −99,892.32, EV −10.19, PF 0.848, maxDD 99.89%,
  REJECT; B1 2,383 trades, WR 40.20%, net −83,038.78, EV −34.85, PF 0.860,
  maxDD 86.35%, REJECT.  Earlier `bybit_v1_v5` results are superseded by the
  fallback adverse-gap fix and retained as historical artifacts.

## [e2e-bybit-0.2.0] — 2026-12-26

### Changed
- `u_max` / `c_max` are now **non-frozen, retrainable gate parameters** (no
  longer validated equal to 0.30/0.30 or 0.35/0.40 by `baseline_id`).  Added
  `GateTuningConfig` and `smc_e2e/gate_tuning.py`: per-fold grid selection on
  the training window (matured labels only; objective `net_lcb`; min 20 trades;
  test never used).  Candidate extraction now builds a widened gate envelope
  so the gate sees training data beyond the old 0.30/0.30 cut.  Full grid is
  written to `gate_tuning.csv`; fold summaries/reports/ledger record selected
  `u_max/c_max`.
- Exit semantics updated to SMC v5: TP1 1.5R **limit/maker** closes 30%; TP2
  2.0R **market/taker** closes remaining 70%; SL market/taker; TP1 fallback
  closes remaining 70% at TP1 (taker / stop-market at TP1) on first pullback
  after price traded strictly beyond TP1 without touching TP2; no breakeven
  move (original SL stays).  Fixed labels fee bug that charged taker fees on
  maker legs.  Same-bar TP1+TP2 = TP1 maker + TP2 taker.
- Bybit execution seam updated: `tp1_limit` (reduce-only Limit), `tp2_market`,
  `stop_loss_market(trigger_price=...)`, `tp1_fallback_stop_market` with
  triggerPrice/triggerBy/triggerDirection; removed old `tp1_market`.
- Tests: 45 passed (added V5 exit/fallback/no-breakeven/GateTuning tests).

### Results (V5 exits + per-fold tunable gate, 13 folds)
- `reports/e2e/bybit_v1_v5` / `bybit_v4_logrun_v5` (identical when tuning on):
  B0 9,809 trades, WR 40.03%, net −97,938.85 USDT, EV −9.98, PF 0.916, maxDD
  98.25%, REJECT; B1 1,845 trades, WR 39.67%, net −60,470.98, EV −32.78, PF
  0.923, maxDD 71.47%, REJECT (7 failed gate checks).  Previous 50/50+BE reports
  (`bybit_v1`, `bybit_v4_logrun`) are historical artifacts.
- Docs synced with the 87-page `分支 · E2E量化交易和scaling law.pdf` discussion
  and round-3 multi-agent audits (`docs/agent_reports/round3_*.md`).

## [e2e-bybit-0.1.0] — 2026-12-26

### Added
- New deterministic E2E pipeline `smc_e2e/` on **Bybit** linear perpetuals with
  universe **BTCUSDT / ETHUSDT / BNBUSDT** (4 → 3 assets, SOL dropped; OKX legacy
  code left intact as an archive). Stages: Bybit lake audit (sha256 + invariants)
  → causal SMC v4 features + panel (58 features, 1h/4h and funding as-of merges,
  cross-sectional features) → factor IC screen → candidate signals → triple-barrier
  net-R labels (fees + funding, v4 TP1 50% + breakeven, TP2 2.0R) → rolling
  walk-forward folds with purge + embargo + label maturity → per-fold LightGBM
  meta-label (threshold on validation only) → deterministic backtest B0 vs B1 →
  metrics / fail-closed gates / attribution → immutable registry / markdown+JSON
  report → guarded Bybit V5 execution seam (`BTCUSDT-LINEAR.BYBIT` mapping,
  order payload builder, signed REST client, demo adapter, dry-run default).
- Configs: `configs/e2e_bybit.yaml` (`v4_1_frozen`, 0.30/0.30 default) and
  `configs/e2e_bybit_v4_logrun.yaml` (`v4_log_run`, 0.35/0.40 ablation).
- CLI: `python -m smc_e2e {audit-data,factors,backtest,e2e,bybit-specs,version}`.
- 43 pytest tests in `tests/` (synthetic lakes; causality/future-mutation, label
  scenarios, simulator costs/funding/no-same-bar, risk, folds, gates fail-closed,
  model registry tamper/activation, execution dry-run/live guard, pipeline smoke).
- Docs: `docs/E2E_ARCHITECTURE.md`, `docs/E2E_BYBIT_RUNBOOK.md`,
  `docs/E2E_CONVERSATION_AUDIT.md`, `docs/agent_reports/` (multi-agent study and
  cross-review reports).

### Results (research only, verdicts REJECT)
- `v4_1_frozen`: B0 4,249 trades, net −97,248 USDT, EV −22.89, PF 0.859;
  B1 1,216 trades, net −50,529, EV −41.55, PF 0.899; gates REJECT.
- `v4_log_run`: B0 12,247 trades, net −99,990, EV −8.16, PF 0.766;
  B1 3,462 trades, net −91,161, EV −26.33, PF 0.870; gates REJECT.

## [5.0.0] — 2026-12-14

### Changed
- Live exit geometry switched to target-price exits: TP1 (1.5R) closes 30% by reduce-only LIMIT at TP1, TP2 (2.0R) closes remaining 70% by LIMIT at TP2; if TP2 is not reached, the first return to TP1 after moving beyond TP1 flattens the remaining 70% (quote-tick monitor + 15m bar backstop); original SL stays, no breakeven move.
- Risk-control update (2026-12-14): rolling halt changed from 20 exit legs to **30 closed rounds** (one result per `_finalize_round`); halt when SL/loss round rate **>= 50%** (win rate <= 50%, boundary included), writing `/logs/halt.json`. Added PnL decay monitor parameters (30-round window, warn when rolling net PnL <= 0 USDT or peak-to-trough cumulative realized PnL drawdown >= 300 USDT; warning only, published in `runtime_state.json`). `research/monitor_guard.py` aligned to the same 30-round rule.
- Data lake volume backfill (2026-12-14): official OKX `history-candles` `vol` backfilled into the 4×1488 governed SMC-window parquets; volume parity vs OKX 1488/1488 exact per symbol; replay `volume_ratio` matches all 1288 live governed decisions at 2 decimals, vs 902/1288 before. Existing tape-derived `volume` was missing up to 3.01% in affected hours; full-bars factor check changed 10/5548 ready bars' 25-pt volume score and removed 2 BTC signals.
- Added rejected-signal shadow logger (`v5/deploy/rejected_signal_shadow.py` + `okx-rejected-shadow.service`) on VPS: logs `SIGNAL ... Gate Passed: False` candidates to `/opt/nautilus/logs/rejected_signals_shadow.jsonl` with bar-level v5 TP1/TP2/SL shadow outcomes and summary JSON.
- Added 5-hour VPS watchdog (`v5/deploy/watchdog_5h.py` + `okx-watchdog-5h.service`) started 2026-12-14 15:18:06 UTC, observing container/shadow services, errors, signals, trades, runtime state and rolling risk controls every 60s.
- 5h watchdog run completed (15:18:06Z-20:18:06Z): 301 polls, 0 container restarts, 24 signals (22 rejected, 2 gate passed), 22 shadow rows / 7 closed (mean -0.1643R), SOL and BTC shorts open with 0 closed rounds/PnL; known noise only (3 startup reconcile ERROR, 9 WebSocket WARN). Fixed shadow logger ANSI/nanosecond timestamp bug (`84e5ac0`) and future watchdog `_TRADE_RE` to capture `ENTRY CONFIRMED ON_ORDER_FILLED`.
- Added env-configurable account/OKX environment (`OKX_ENVIRONMENT`, `OKX_ACCOUNT_ID`) to v5 strategy, `--container/--log-dir` to shadow logger, and `NAUTILUS_BASE_DIR/OKX_SIMULATED` to snapshot server.
- Deployed parallel live dayuan instance (`nautilus-okx-live-dayuan`, account `OKX-DAYUAN-001`, OKX live environment) alongside demo instance; same v5 strategy/risk controls, separate logs/state; live shadow and read-only snapshot services active on port 8788.
- Critical sizing fix: verified OKX swap specs (BTC/ETH/SOL minSz=lotSz=0.01 contract, BNB minSz=lotSz=1 contract; BTC min order 0.0001 BTC); replaced integer `max(1, contracts)` sizing with USDT-equity/risk-budget derived fractional contracts aligned to lotSz, skip if below minSz; updated strategy, both VPS instances, declared specs in `v5/configs/okx_instrument_specs.json` and runtime_state. Demo open BTC 10-contract position rehydrated intact.
- Pending-entry timeout and exit cancellation now track Order objects and cancel via ClientOrderId; exit legs are matched by client order id (TP1/TP2 limit orders, flatten order).
- Dashboard and snapshot API updated to SMC v5; stats can be reset at cutover via `/opt/nautilus/logs/version.json` (`stats_since_utc`) filtering old fills/positions/funding and equity history.

### Added
- `v5/` versioned deployment artifact (`strategy/`, `configs/`, `deploy/cutover_reset.py`, `deploy/snapshot_server.py`, `dashboard/`, README).
- `v5/deploy/cutover_reset.py` to cancel pending orders, market-close positions, verify flat during version reset.

## [4.3.0] — 2026-12-15

### Added
- 看板左侧 `demo` / `live` 两个账户标签，对应 OKX-DEMO-001 与 OKX-DAYUAN-001 两套快照服务（8787 / 8788）。
- 看板新增页面：总览、策略、单策略详情（累计盈亏、回撤、月度盈亏热力图、按方向盈亏、交易记录）、交易记录（策略/方向/日期筛选与分页）、风险与归因占位页。
- 快照服务新增 `/analytics`（策略级指标、累计盈亏曲线、月度盈亏、交易列表）与 `/tickers`（OKX 公共行情），以及 `?account=` 对端代理。
- Vercel 函数支持 `account` 参数，并新增 `SNAPSHOT_URL_LIVE` / `SNAPSHOT_TOKEN_LIVE`。

### Changed
- 看板布局对齐 Quant-Performance-Dashboard 的面板划分，原有板块全部保留，面板文字中文化。
- 快照服务统一为单一版本：环境变量配置数据目录、OKX 模拟盘开关、版本统计起点。

## [4.2.0] — 2026-12-13

### Added
- qlib Alpha158 风格的 30+ 因子单轮挖掘（IS 2024-01..2025-06，OOS 2025-07..2026-12）。
- 因子 AUC/IC 评估、IS 80 分位过滤、IS/OOS 55/55 门禁检验。
- `research/factor_mining.py`、`mined_factors.csv`、`mining_report.md`。

### Findings
- 仅 `VMA5` 通过 IS AUC 初筛（0.528），OOS AUC 0.499，无样本外区分度。
- 过滤后 IS 47.6%、OOS 44.5%，未通过 55/55 门禁。
- 单轮挖掘不足；需要多轮 RD-Agent/AlphaGPT 搜索与新数据源。

## [4.1.0] — 2026-12-13

### Added
- 波动率/指数因子研究：DVOL-BTC/ETH、BVIV/EVIV、CMC20 日频因子（IC、分位、复合过滤）。
- 2024–2026 Binance 15m 长周期 Nautilus 回测（7,376 回合）。
- 成本/复利/滑点、月度 IS/OOS、自然年、蒙特卡洛分析。
- 滚动胜率停机与再训练门禁：`research/monitor_guard.py`。
- 独立多智能体审计（前视、费用、部分止盈、监控排序）并修复。

### Findings
- 净胜率 39.9%，毛 +42.5k，费用+滑点 -234.4k，净 -191.8k；复利权益归零。
- 36 个月中 0 个月满足 IS/OOS 双 55% 门禁；近 20 笔胜率 45%，触发停机。
- 因子过滤把净亏损从 -107k 收窄到 -7.3k，但胜率仍仅 41%。
- 结论：现有规则不足以覆盖成本，需要 RD-Agent/AlphaGPT 级别的新因子搜索。

## [4.0.0] — 2026-12-13

### Retained / Changed
- **保留分支 IF-1b**：TP1 触发时平掉 50% 仓位，剩余仓位止损移至保本，余仓持有至 TP2。
- **保留单标的 3 连亏冷却**：连续 3 笔亏损后暂停该标的 48 根 15m K 线（12 小时），到期自动解封。
- 实盘脚本回退到日志基线波动参数：止损 `1.5×ATR14`、回踩阈值 `0.50×ATR14`。
- 保留日志实测主参数：`risk_pct=1%`、`min_score=60/58`、`u_max=0.35`、`c_max=0.40`、`tp2_r=2.0`、`limit_offset=0.20×ATR`。

### Added
- 完整 NautilusTrader 回测/复现套件：因果特征复刻、冷启动对齐、信号逐 bar 对账、逐笔对齐、情景矩阵。
- CryptoHFTData 逐笔 → 15m 治理湖管线（原始层 / 治理层 / manifest / 不变量审计 / OKX 官方 K 线对账）。
- 逐笔与逐时 CSV 台账：`trades_detail_*`、`roundtrips_*`、`compare_*`、`compare_summary.csv`。
- 优化过程与参数溯源文档（README §5）。

### Results (reproduction window 2026-10-02 → 2026-10-15)
- 信号：151 个日志事件，严格一致 69（45.7%），方向一致 119（78.8%），门控一致 118。
- 冷启动：8 组 WARMUP 中 7 组完全一致（含启动瞬间未完成柱）。
- 保留分支回测：171 个持仓回合，净 **+8,064.34 USDT**，胜率 **58.11%**，最大回撤 **-6,262.01**。
- 逐笔匹配（±1 根 15m，按标的）：48/127 = 37.80%，方向 100%，出场原因 93.75%，入场价中位差 0.079 bps。

## [3.4.0] — 2026-12-13

### Added
- IF 情景矩阵：
  - IF-1a：TP1 = 1.5R 全额止盈 → 净 -3,888.38，胜率 45.24%，回撤 -10,679.78；
  - IF-1b：TP1 平 50% + 保本 → 净 +8,064.34，胜率 58.11%，回撤 -6,262.01；
  - IF-2：取消 3 连亏冷却 → 净 -4,839.70，胜率 36.74%，回撤 -13,264.30。

### Findings
- 冷却机制是正贡献：取消后收益转负、回撤接近翻倍。
- TP1 全额止盈会砍掉 2R 主浪；半仓 + 保本显著优于全额与不启用。

## [3.3.0] — 2026-12-13

### Added
- 运行时参数反推实验：`SL=1.64×ATR`、`pullback=0.55×ATR`。
- 对照回测：净 +1,258.42（基准出场）/ +1,561.32（IF-1b + 冷却）。

### Findings
- 校准后评分与 u 的绝对差中位数降为 0，但逐笔匹配未改善（40.16% vs 基准 42.52%）。
- 结论：校准只修正了特征标度，不解决 volume 漏捕与撮合差异。已回退，仅保留为对照。

## [3.2.0] — 2026-12-13

### Added
- `signal_parity.py`、`warmup_check.py`、`align_report.py`、`export_and_compare.py`。
- 治理数据与 OKX `history-candles` 逐根对账报告。

### Findings
- 4 标的 × 1488 根 15m，缺失 0；OHLC 99.0%–100% 精确一致，volume 16.3%–98.3% 一致。
- 信号方向一致 78.8%，严格一致 45.7%。

## [3.1.0] — 2026-12-13

### Added
- `data/ingest_okx_trades_15m.py`：CryptoHFTData 小时级逐笔 → 15m OHLCV 治理管线。
- 左开毫秒时间索引、zstd-7、row group 100k、五大数学不变量、缺陷清单、manifest。

## [3.0.0] — 2026-12-13

### Changed
- 依据 2026-10-02 → 2026-10-15 实盘日志反推并落地运行参数：
  - `min_score`：BTC/ETH/BNB 60、SOL 58；
  - `risk_pct`：1.0%（日志 `Risk Budget=$963.94 / equity $96,394.22`）；
  - `tp2_r`：2.0（127 笔开仓反推）；
  - `u_max/c_max`：0.35/0.40（日志出现 `C=0.400` 放行）；
  - `limit_offset_mult`：0.20×ATR（挂单价反推中位 0.203）。
- 归档参数（70 分 / 0.28 / 3.2R / 0.1%）保留为对照。

## [2.0.0] — 2026-10-31

### Added
- 归档版 `smc_live_trader_v2_archived.py`：4 资产事件驱动矩阵、Dirichlet 门控、
  组合并发协调器、60 根 REST 冷启动、孤儿仓接管。
- `LIVE_VS_BACKTEST_AUDIT_REPORT.md`、`MICRO_EXECUTION_ALPHA_EXPERIENCE.md`。

## [1.0.0] — 2026-10-02

### Added
- 初始 4 资产 SMC 趋势回踩策略，OKX Demo 实盘运行。
