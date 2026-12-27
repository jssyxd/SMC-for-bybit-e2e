# SMC_v4 → Bybit E2E architecture

> Scope: transform the SMC v4 strategy (originally 4-symbol OKX, `strategy/` +
> `backtest/` + `v5/` legacy) into a deterministic end-to-end research/backtest
> pipeline on **Bybit USDT linear perpetuals**, universe **BTCUSDT / ETHUSDT /
> BNBUSDT** (4 → 3 assets; SOL dropped), trained and backtested on the Bybit
> historical OHLCV lake.  Legacy OKX code stays in the repo as an archive and
> is not imported by the new path.

Study inputs: RD-Agent tutorial chapter 4
(`https://chcc.blog/rdagent/tutorial_chapter4_overview/` and its quant case),
the prior SMC_Bybit multi-agent conversation, independent multi-agent audits
(`docs/agent_reports/`), the `分支 · E2E量化交易和scaling law.pdf` discussion,
and `SMC_v5_for_BYBIT@automation/deterministic-research-loop` exit semantics.

## 1. Pipeline (tutorial chapter-4 stages → modules)

```
Bybit governed lake (15m/1h/4h + 8h funding)
  │  audit/validate + sha256                       smc_e2e/data/bybit.py
  ▼
causal feature panel (SMC features + extra price/vol/HTF/funding/XS)
  │  factor IC screen (diagnostic only)            smc_e2e/features/{smc,panel,factor_eval}.py
  ▼
candidate envelope (SMC score + Dirichlet gate envelope)
  │  per-fold u_max/c_max selection on training    smc_e2e/gate_tuning.py
  ▼
triple-barrier net-R labels (V5 exits, fees + funding)  smc_e2e/labels/triple_barrier.py
  ▼
rolling walk-forward folds (train / validation / test)  smc_e2e/evaluation/walkforward.py
  │  purge + embargo + label-maturity cutoff
  ▼
LightGBM meta-label per fold (threshold on validation only) smc_e2e/models/meta_label.py
  ▼
deterministic backtest B0 (rule + per-fold gate) vs B1 (model-gated)
                                                   smc_e2e/backtest/{simulator,metrics}.py
  ▼
metrics / gates / attribution → immutable registry → report
                                                   smc_e2e/pipeline/e2e.py, smc_e2e/models/registry.py
  ▼
Bybit execution seam (instrument ids, V5 order payloads, signed REST, guarded demo)
                                                   smc_e2e/execution/bybit.py
```

Deterministic and LLM-free: no agent or language model runs inside the loop.
An agent may only read reports/ledger and propose new versions offline.

## 2. Package layout

```
smc_e2e/
  config.py              E2EConfig dataclasses, YAML loader, validate_config(), canonical hash
  types.py               BAR_MS/TF_MS, Bar, Signal, Fold
  data/bybit.py          load_bars / load_funding / validate_* / audit_universe / symbol mapping
  data/bybit_backfill.py resumable 1m/mark/funding monthly-part backfill + manifest
  data/bybit_tick_l2.py  resilient per-trade tick + L2 ob500/ob200 archive backfill
                         (parquet full-delta/depth or raw-only zip retention), fast
                         pyarrow CSV parser, audits and tick/L2 manifest
  features/smc.py        causal SMC features, Dirichlet gate, candidate envelope
  features/panel.py      causal feature panel (58 features), HTF/funding/XS as-of merges
  features/factor_eval.py factor IC / RankIC diagnostic table
  gate_tuning.py         legacy per-fold grid selection of non-frozen u_max / c_max
  selection_validation.py monthly nested IS/OOS lookback windows, weighted selection, monthly slice metrics
  evaluation/overfitting.py PSR / Deflated Sharpe Ratio / PBO-CSCV diagnostics
  labels/triple_barrier.py  per-candidate path simulation → net R / win / outcome_close_ms
  backtest/simulator.py  SMCv4Backtester (limit entry t+1..t+3, V5 exits, costs, funding, risk)
  backtest/metrics.py    round_metrics, block/month-cluster bootstrap LCB, gates, attribution
  evaluation/walkforward.py rolling folds, matured_mask, fold_summary
  risk/engine.py         Bybit specs, sizing, split_exit_qty, RiskEngine (cooldown/loss streak)
  models/meta_label.py   LightGBM binary meta-label + validation threshold selection + save/load
  models/registry.py     immutable sha256 manifest registry (manual activation only)
  execution/bybit.py     instrument id mapping, V5 order payloads (TP1 limit / TP2 market /
                         SL + TP1 fallback stop-market), Bybit V5 client, guarded demo adapter
  pipeline/e2e.py        run_e2e / run_baseline_backtest / report writer
  export_slices.py       per-slice parameter/trade CSV + LightGBM weights summary +
                         Kaggle-style notebook exporter (read-only over an E2E run)
  parity/nautilus_*.py   isolated NautilusTrader v2 preflight, V5 fixture parity,
                         production prep + BacktestNode/ParquetDataCatalog harness
repro.py               deep 61-check reproducibility validation + Kaggle archive builder
  cli.py, __main__.py    python -m smc_e2e <audit-data|factors|backtest|e2e|bybit-specs|
                         backfill-data|backfill-tick-l2|audit-tick-l2|version>
configs/e2e_bybit.yaml           default config (provenance baseline_id v4_1_frozen)
configs/e2e_bybit_v4_logrun.yaml legacy provenance v4_log_run (defaults 0.35/0.40; same tuning)
tests/                           75 pytest tests (synthetic lakes; no network/real data)
docs/E2E_*.md, docs/agent_reports/
```

## 3. Frozen vs tunable decisions

| Decision | Value | Notes |
|---|---|---|
| Universe | `BTCUSDT`, `ETHUSDT`, `BNBUSDT` | exact 3; SOL rejected by `validate_config` / `normalize_symbol` |
| Venue / data | Bybit `linear` perpetual, 15m primary + 1h/4h context | governed lake + `funding_rate_bybit` |
| Naming | internal `BTCUSDT`; Nautilus `BTCUSDT-LINEAR.BYBIT`; alias `BTCUSDT.LINEAR` accepted on input | `smc_e2e/data/bybit.py`, `smc_e2e/execution/bybit.py` |
| Gate parameters — non-frozen | `u_max`, `c_max` are retrainable: defaults 0.30/0.30 (`v4_1_frozen` provenance) or 0.35/0.40 (`v4_log_run`) are fallback defaults only. Each natural-month slice selects from the protected grid (6×5, objective `net_lcb`, min 20 trades) using weighted IS half-month rows from three lookback windows ending at T-2d: `[T-32d,T-2d)` w=1.0, `[T-93d,T-33d)` w=0.5, `[T-730d,T-2d)` w=0.2 (additive overlap). DSR/PBO diagnostics are computed on inner OOS half-month trials and across monthly folds. | `configs/e2e_bybit*.yaml` `gate_tuning` (protected block unchanged) + `selection_validation`; `smc_e2e/selection_validation.py`, `smc_e2e/evaluation/overfitting.py`; outer test month never used for selection; `max_belief_min=0.50` stays fixed |
| Frozen geometry / V5 exits | EMA 20/50/96, ATR 14/50, vol SMA 20, pullback 0.50×ATR, entry limit 0.20×ATR, SL `max(1.5×ATR, 0.5%)`, TP1 1.5R limit maker 30%, TP2 2.0R market taker 70%, TP1 fallback taker at TP1 on first pullback after trading beyond TP1 without TP2, original SL stays (no breakeven), pending 3 bars | `validate_config` asserts these for known baselines; ablations need `baseline_id: custom`; mirrors `SMC_v5_for_BYBIT@automation/deterministic-research-loop` live semantics |
| Exit fill model | entry **limit/maker** (2.0 bps); TP1 **limit/maker** (2.0 bps); TP2 / SL / TP1 fallback **market/taker** (5.5 bps); same-bar TP1+TP2 = TP1 maker + TP2 taker; conservative SL-first intrabar | Bybit linear perps; 1-unit-base-qty labels; `execution/bybit.py` builds limit TP1, market TP2, stop-market SL/fallback payloads |
| Max concurrent | 3 | explicit deviation from legacy v4 4 for the 3-symbol universe |
| Risk | 1% free-equity risk per signal, 0.90 margin pool, 3× leverage; per-symbol 3-loss → 48-bar cooldown | global daily-loss / kill-switch overlays exist but default **off** for research OOS (SMC v4 live has cooldown only) |
| Data freshness | 15m ends 2026-12-23 20:45 UTC; 1h 2026-12-22 15:00; 4h 12:00; funding 2026-12-24 16:00 | stale HTF tail is merged causally as-of and documented; on-disk manifest/audit are stale so `audit-data` re-validates files and hashes them |

## 4. Anti-lookahead / leakage controls

- Every feature at bar close `t` uses bars with `close_ms <= t`; HTF bars merge
  only when `htf_close_ms <= t` (as-of backward); funding merges as-of
  `ts_event <= t`.  No `bfill`, centered rolling, or negative shift.
- Entry orders from a signal at bar `t` fill only on bars `t+1..t+3`; labels
  and simulator share one V5 geometry (limit entry, conservative stop-first
  intrabar, TP1 30% limit maker, TP2 70% market taker, SL market taker, TP1
  fallback, original SL, gap-open handling).
- Labels carry `outcome_close_ms`; training/validation rows require
  `outcome_close_ms <= cutoff - (purge_bars + embargo_bars) * 15m` and
  `filled & valid & funding_complete & features_complete`.
- `u_max` / `c_max` are selected per natural-month fold from training-only
  nested lookback windows ending at `T-2d` (2 recent days never trained on):
  `[T-32d,T-2d)` weight 1.0 (1 month), `[T-93d,T-33d)` weight 0.5 (2 months),
  `[T-730d,T-2d)` weight 0.2 (2 years, overlapping; weights add where windows
  overlap).  Each calendar month inside a window is split into IS (UTC day
  <=15) and OOS (day >15): grid selection uses weighted IS rows only; OOS
  half-month rows are reserved for nested validation and DSR/PBO diagnostics.
  Labels must mature (`outcome_close_ms < T - 2d`) and satisfy filled/valid/
  feature/funding completeness; the outer monthly test month never enters
  selection.  Full grid/IS/OOS stats are saved in `gate_tuning.csv`, and
  `selection_validation.json` + `selection_trial_matrix.csv` + `selection_outer_trial_matrix.csv` record windows,
  nested OOS metrics, per-fold and aggregate DSR/PBO diagnostics.  Protected
  Gate/risk/cost/holdout policy blocks are unchanged.  `export_slices.py`
  writes per-slice `trades_b0.csv` / `trades_b1.csv`, frozen `model.txt` weights,
  `model_params.json`, feature-importance/weight summaries, `lookahead_audit.csv`
  and `walkforward_slices_kaggle.ipynb`; every slice keeps train_end <= val_start
  <= test_start and excludes the recent 2 days from selection (`lookahead_ok`).
  Historical tick/L2 staging supports resumed full-range raw-archive mode
  (`--l2-raw-only`, complete ob500/ob200 zips + daily tick parquet) alongside
  the production slice's parsed delta/top-20-depth parquet.
- Per-fold LightGBM is trained on the train window only; threshold is chosen
  on the validation window only (`choose_threshold`); if validation has fewer
  than `min_val_trades` the fold abstains (`insufficient_val`) instead of using
  an unvalidated threshold.
- Test windows are used for evaluation only; they are never used for fitting,
  gate selection, feature selection or threshold choice.  The continuous OOS
  simulator spans `[first_test_start, last_test_end)` so drawdown/Sharpe come
  from one continuous equity curve (no pseudo-drawdown from resetting 100k
  slices).
- `audit_universe` fail-closed: missing/duplicate/unsorted/off-grid/gapped bars
  or malformed funding abort the pipeline.  Funding must cover every evaluated
  round or gate `funding_complete` fails.
- Future-mutation tests (`tests/test_features.py`) rebuild the panel after
  mutating all bars/HTF/funding after a probe timestamp and assert bit-identical
  values at/before the probe.

## 5. Backtest semantics

- Entry: limit `close - dir*0.20*ATR14`, valid `t+1..t+3` (never same bar);
  qty from Bybit specs (step/minQty/minNotional) with risk budget and margin cap.
- Exits (SMC v5): conservative SL-first when SL and TP/fallback touch the same
  bar; SL is market/taker with adverse gap fill; TP1 1.5R is a limit/maker
  close of 30%; TP2 2.0R is a market/taker close of the remaining 70%; once
  TP1 is filled and price trades strictly beyond TP1 without touching TP2,
  the first pullback to TP1 closes the remaining 70% at TP1 (taker; live
  STOP_MARKET at TP1); the original SL stays in place (no breakeven move).
  Same-bar TP1+TP2 fills TP1 at limit and TP2 at market.  Open positions at
  the end of the requested window are force-closed (`END_OF_WINDOW`, not
  counted in loss streak/cooldown).
- Costs: maker 2.0 bps on entry and TP1 limit; taker 5.5 bps on TP2, SL and
  TP1 fallback, optional adverse slippage; funding charged on remaining qty at
  each settlement in `[entry_close_ms, exit_close_ms)` (long pays positive
  rates; short receives).
- Risk: per-symbol 3-loss → 48-bar cooldown, max 3 concurrent, score-weighted
  batch allocation, risk 1% of free equity, 0.90 margin pool, 3× leverage.
  Optional overlays (`enable_daily_loss_limit`, `enable_kill_switch`) are
  available for live/demo and off by default for research.
- Metrics: net PnL / net expectancy (USDT per trade) primary; win rate is a
  diagnostic only.  `bootstrap_net_lcb` = 5-trade block bootstrap LCB;
  `bootstrap_month_lcb` = month-cluster bootstrap LCB.  `max_drawdown_pct` is
  a fraction (0.20 = 20%).  Sharpe is annualized from daily realized PnL
  (diagnostic).

## 6. Gates (fail-closed)

`smc_e2e/backtest/metrics.py:gate_verdict` — OOS must have ≥ 100 trades,
net expectancy > 0 with positive net PnL, PF ≥ 1.2, max drawdown ≤ 20%,
bootstrap LCB > 0, month-cluster LCB > 0, Sharpe ≥ 0, positive fold ratio
≥ 0.5, funding complete for every round.  Missing `fold_stats` fails closed.
The registry never auto-activates a version; the pipeline never promotes.

### Measured results — monthly nested 1m execution + V5 exits (2026-12-27, 36 monthly slices)

Gatekeeper-integrated monthly runs: `reports/e2e/bybit_1m_monthly_v1`
(`configs/e2e_bybit.yaml`) and `reports/e2e/bybit_1m_monthly_v4_logrun`
(`configs/e2e_bybit_v4_logrun.yaml`), both with `governance_verdict.json` PASS.
Walk-forward `train 18m / val 3m / test 1m / step 1m`, start 2022-04-01, end
2026-12-24 (last fold partial), continuous OOS 2024-01-01..2026-12-24 (36
natural months).  Gate selection uses monthly nested training-only windows
ending T-2d with partial-month IS/OOS split; all 36 folds selected (0 fallback;
u distribution 0.20×3, 0.25×15, 0.30×18; c distribution 0.30×5, 0.35×31).
`baseline_id` / default `u_max,c_max` are fallback provenance only; protected
`gate_tuning` block unchanged.

| Arm | OOS trades | Win rate | Gross PnL | Fees | Funding | Net PnL | Net EV/trade | PF | Max DD | Verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| B0 rule with monthly gate | 10,730 | 40.13% | +18,831.35 | −116,887.99 | −1,888.00 | −99,944.64 | −9.31 | 0.861 | 99.95% | REJECT |
| B1 LightGBM meta-label | 1,871 | 41.37% | +58,344.46 | −124,340.59 | −2,423.73 | −68,419.85 | −36.57 | 0.905 | 80.24% | REJECT |

B1 failed checks: `net_expectancy_positive`, `profit_factor`,
`max_drawdown_pct`, `bootstrap_net_lcb`, `bootstrap_month_lcb`, `sharpe`,
`positive_fold_ratio` (14/35 active months = 0.40 < 0.5).  B0 positive months
5/36 (0.1389); bootstrap LCB −13.71 (B0) / −71.29 (B1); month-cluster LCB
−14.81 / −85.50; Sharpe −1.99 / −1.40; avg R −0.1033 / −0.0748; zero
funding-incomplete rounds.  Monthly slice worst/best: B0 2024-02 −32,074.79 /
2024-08 +8,597.26; B1 2025-09 −31,735.09 / 2024-08 +11,567.76.  B1 attribution:
STOP_LOSS −719,074.74, TP1_FALLBACK +504,605.92, TP2 +146,048.97.
DSR/PBO diagnostics: nested active-trial DSR 0.0 (observed SR 0.928 vs
benchmark 5.927; 27/30 active) and PBO 0.0; outer test-month active-trial DSR
≈0 (observed SR −0.018 vs benchmark 0.748; 24/30 active) and PBO 0.5714.
The previous 13×3m 1m runs (`bybit_1m_v1` / `bybit_1m_v4_logrun`), 15m runs and
pre-fallback-gap-fix runs are retained as historical artifacts only.

The honest conclusion matches the prior 58-month lab NO-GO: on Bybit 15m
signals with 1m OHLCV/mark execution, Bybit fees/funding and conservative
fills, neither the rule nor the LightGBM meta-label gate has positive net
expectancy.  The prior
50/50+breakeven run reports (`reports/e2e/bybit_v1`, `reports/e2e/bybit_v4_logrun`)
are retained only as historical artifacts of the earlier exit model.

## 6.1 1m execution integration (next stage)

- Signal/feature timeframe remains **15m** (`universe.timeframe`); execution
  resolution is `data.execution_timeframe` (`15m` legacy or `1m`).
- **1m path** (`execution_timeframe: 1m`): entry limit valid on 1m bars in
  `(signal_close_ms, signal_close_ms + 3*15m]`; entry fill at limit (maker);
  exits evaluated on 1m bars strictly after the entry-fill minute; V5 exit
  rules unchanged (TP1 limit maker 30%, TP2 market-if-touched/taker 70%, SL
  stop-market/taker, TP1 fallback stop-market/taker at TP1, adverse gap at
  open, original SL never moved); same conservative rule on a single 1m bar
  (SL first; same-bar TP1+TP2 = maker TP1 + taker TP2).
- **1m mark funding**: labels/simulator use 1m mark close at real settlement
  timestamps; funding cadence is derived per symbol from the funding data
  (not hardcoded 8h), with `funding_complete` checked against actual events.
- **1m data staging**: `smc_e2e backfill-data` fills
  `data_staging/bybit_1m`, `bybit_mark`, `bybit_funding` for the research
  window `[2021-12-21, 2026-12-25)` (before sealed holdout) and writes
  `data_staging/data-manifest.json`; `audit_universe` audits 1m/mark hashes,
  gaps, OHLC and coverage when `execution_timeframe=1m`; Gatekeeper verifies
  those audit entries and hashes.
- **NautilusTrader v2 parity**: isolated Python 3.14 env
  `/home/da/.venvs/nautilus-v2` (`nautilus_trader==2.0.0rc12`).
  `smc_e2e/parity/nautilus_v2_preflight.py` verifies Bybit adapter imports,
  BacktestNode, and Bybit fee/instrument fixtures. `nautilus_v5_parity.py`
  runs 11 deterministic 1m fixtures through real `BacktestEngine` and compares
  against the Python 1m label reference: fallback, fallback adverse gap,
  same-bar TP1+TP2, TP1-then-original-SL, SL, SL gap, short TP1+TP2, entry expiry,
  minQty split, and `FundingRateUpdate` funding settlement. Results:
  `reports/nautilus_v5_parity.json`.

## 7. Known limitations / next steps

- Research staging now has full 1m/mark/funding (BTC/ETH/BNB) for the
  pre-holdout window; governed 15m lake and legacy 1h/4h tails remain
  unchanged (as-of merged, causal but stale).  Tick archive backfill
  (`smc_e2e/data/bybit_tick_l2.py`) now supports both per-trade days and L2
  order-book archive slices: the production proof covers 2024-04-01..04
  trade ticks (8,877,827 trades, 9 files) and 2024-04-02 07:00–19:00 UTC L2
  ob500 (99,096,814 delta rows / 1,280,206 events, 123,307 top-20@1s depth
  snapshots, raw full-day zips retained).  Full available L2 history
  (2023-01-18..2026-12-24, ~666GB compressed for 3 symbols plus ~203GB trade
  ticks) exceeds current CIFS capacity; the resumable day/slice CLI remains
  ready for expanded storage.
- **NautilusTrader v2 production run** (`nautilus_prod_prep.py` +
  `nautilus_prod_backtest.py`) builds a `ParquetDataCatalog` with 1m bars,
  mark, funding, 2,206,609 trade ticks and 123,307 L2 depth snapshots and runs
  `BacktestNode` with `bar_execution=False` / `trade_execution=True` on the
  12h 2024-04-02 window.  V5 partial fills, TP1 fallback (with managed L2 book
  guard for already-crossed TP1), funding and risk sizing are handled; account
  PnL reconciles with round metrics.  Result: 15 rounds, win 46.67%, net
  +978.02, EV +65.20, PF 1.141, maxDD 4.65% vs Python 1m reference 16 rounds,
  net +1,000.68, EV +62.54, PF 1.146, maxDD 3.55%, funding identical
  (−48.55765).  Single-slice production proof; no alpha claim.  Full-history
  production-scale parity/migration of final acceptance authority remains
  next-stage work.
- Locked future holdout `[2026-12-25, 2027-12-25)` is enforced by the protected
  Gatekeeper (no unlock issued).  DSR/PBO diagnostics are now computed for the
  u_max/c_max monthly nested selection surface; they are research diagnostics
  (not new protected Gate thresholds), and model-threshold selection still has
  no separate DSR correction.
- Funding interval is data-derived per symbol and 1m path uses mark close at
  settlement; the legacy 15m path still uses 15m bar close for funding.
- Single model family (LightGBM binary meta-label); a `net_r` regression arm,
  uniqueness/recency weights, calibration/Brier reporting and a second model
  family are natural next experiments.
- Label simulation is per 1 unit of base quantity; live order sizes are rounded
  to Bybit steps/min-notional; Nautilus minQty fixture verifies the split
  behavior at the exchange minimum.
- The working tree's legacy `strategy/`, `v5/`, `backtest/`, `data/` OKX code
  remains untouched and is not part of the new E2E path.
