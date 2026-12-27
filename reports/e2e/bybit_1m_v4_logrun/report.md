# SMC v4 → Bybit E2E run report

- generated (UTC): 2026-12-26T16:36:59.818086+00:00
- config: `smc_v4_bybit_e2e` v0.1.0, baseline `v4_log_run`, hash `a838f62f982e8e32`
- universe: BTCUSDT, ETHUSDT, BNBUSDT on BYBIT LINEAR (15m)
- data audit: PASS (0 errors)

## Pipeline stages (tutorial ch.4 mapping)

data audit → causal SMC/panel features → factor IC screen → candidate signals → triple-barrier net-R labels → walk-forward train/validation/test (purge + label maturity) → LightGBM meta-label → deterministic backtest B0/B1 → gates → registry/report

## Data & labels

- candidate envelope: 106419 (default-gate 106419, filled 91895, valid 91895, win rate 0.4043, mean net_r -0.0992)
- feature count: 58; factor IC rows: 58

## Walk-forward folds

| fold | val→test | gate(u_max,c_max) | train_n | val_n | test_cand | val_trades | threshold | val_EV_R |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 2023-10..2023-12 | (0.2,0.3) | 2739 | 474 | 510 | 55 | 0.5 | -0.0457 |
| 1 | 2024-01..2024-03 | (0.25,0.35) | 22644 | 3916 | 4642 | 308 | 0.45 | -0.0237 |
| 2 | 2024-04..2024-06 | (0.3,0.3) | 2773 | 452 | 567 | 74 | 0.5 | 0.3570 |
| 3 | 2024-07..2024-09 | (0.3,0.3) | 2728 | 500 | 557 | 30 | 0.6 | -0.0491 |
| 4 | 2024-10..2024-12 | (0.3,0.3) | 2778 | 497 | 575 | 34 | 0.55 | 0.4694 |
| 5 | 2025-01..2025-03 | (0.3,0.35) | 23429 | 4039 | 4291 | 95 | 0.5 | 0.0369 |
| 6 | 2025-04..2025-06 | (0.3,0.35) | 23945 | 3688 | 4498 | 27 | 0.55 | 0.2574 |
| 7 | 2025-07..2025-09 | (0.3,0.35) | 23666 | 3870 | 4629 | 71 | 0.55 | 0.1881 |
| 8 | 2025-10..2025-12 | (0.25,0.35) | 23612 | 3946 | 4449 | 182 | 0.5 | -0.0828 |
| 9 | 2026-01..2026-03 | (0.25,0.35) | 23522 | 3854 | 4332 | 2248 | 0.4 | -0.1222 |
| 10 | 2026-04..2026-06 | (0.25,0.35) | 23395 | 3738 | 4278 | 677 | 0.45 | 0.0047 |
| 11 | 2026-07..2026-09 | (0.3,0.35) | 23178 | 3680 | 4233 | 137 | 0.5 | 0.0720 |
| 12 | 2026-10..2026-12 | (0.3,0.35) | 22828 | 3582 | 3862 | 215 | 0.5 | 0.0070 |

## OOS backtest comparison (continuous test span)

| metric | B0 frozen SMC v4 | B1 LightGBM meta-label |
| --- | --- | --- |
| trades | 9979 | 1864 |
| win_rate | 0.3983 | 0.4211 |
| gross_pnl | 4981.5417 | 43132.8979 |
| fees | 104027.4003 | 102886.5374 |
| funding | 917.6566 | 1239.3373 |
| net_pnl | -99963.5152 | -60992.9768 |
| net_expectancy | -10.0174 | -32.7216 |
| bootstrap_net_lcb | -14.5788 | -59.7905 |
| profit_factor | 0.8390 | 0.9016 |
| max_drawdown_pct | 0.9996 | 0.7027 |
| sharpe | -1.9400 | -1.4482 |
| avg_r | -0.1117 | -0.0514 |

### Gates

- B1 verdict: **REJECT**
- failed checks: ['net_expectancy_positive', 'profit_factor', 'max_drawdown_pct', 'bootstrap_net_lcb', 'bootstrap_month_lcb', 'sharpe', 'positive_fold_ratio']
  - `min_oos_trades`: value=1864 threshold=100
  - `net_expectancy_positive`: value=-32.721554058182974 threshold=0.0
  - `profit_factor`: value=0.9015920932404365 threshold=1.2
  - `max_drawdown_pct`: value=0.7027344167841358 threshold=0.2
  - `bootstrap_net_lcb`: value=-59.790505173581025 threshold=0.0
  - `bootstrap_month_lcb`: value=-59.801879954448715 threshold=0.0
  - `sharpe`: value=-1.448152675963514 threshold=0.0
  - `positive_fold_ratio`: value=0.46153846153846156 threshold=0.5
  - `funding_complete`: value=0 threshold=0

### B0 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 3386 | 0.3975 | -15175.26 | -4.4818 |
| BTCUSDT | 2978 | 0.3966 | -50243.33 | -16.8715 |
| ETHUSDT | 3615 | 0.4006 | -34544.93 | -9.5560 |

### B0 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_LOSS | 6004 | 0.0000 | -620904.47 |
| TP1 | 188 | 1.0000 | 93.48 |
| TP1_FALLBACK | 3006 | 1.0000 | 383553.77 |
| TP2 | 781 | 1.0000 | 137293.70 |

### B1 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 671 | 0.4307 | -11112.52 | -16.5611 |
| BTCUSDT | 570 | 0.4123 | -28154.45 | -49.3938 |
| ETHUSDT | 623 | 0.4189 | -21726.00 | -34.8732 |

### B1 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_LOSS | 1079 | 0.0000 | -619797.52 |
| TP1_FALLBACK | 612 | 1.0000 | 415369.15 |
| TP2 | 173 | 1.0000 | 143435.39 |

## Honest caveats

- Bybit lake is OHLCV-only (15m/30m/1h/4h) + 8h funding; no L2/order-flow/ticks. Intrabar path is conservative (stop-loss first when SL/TP touch the same bar).
- Entry is a resting limit at close -/+ 0.20*ATR valid t+1..t+3; V5 exits: TP1 1.5R limit (maker, 30%), TP2 2.0R market (taker, remaining 70%), SL market (taker), TP1 fallback (taker at TP1 on first pullback after trading beyond TP1 without TP2); original SL stays in place after TP1 (no breakeven move). Bybit maker 2.0 bps / taker 5.5 bps; funding is charged on open positions at every settlement in [entry_close_ms, exit_close_ms) (long pays positive rates).
- Training/validation labels must mature before boundary - (purge + embargo) bars; test fold data is never used for fitting or threshold selection. A fold with insufficient validation trades abstains (no model-gated signals).
- Execution path: 1m; 1m mode uses 1m OHLCV + 1m mark staging from the research backfill (never holdout); funding settlements use real ts_event cadence per symbol.
- baseline_id=v4_log_run is provenance only; u_max/c_max are non-frozen and re-selected per fold from the training window (matured labels, grid search; test never used). The last fold may be partial when walkforward.end clamps it.
- execution timeframe: `1m` (signal/features 15m); labels/simulator/backtest use the configured execution bars; 1m mode uses 1m mark close for funding. NautilusTrader v2 parity is verified separately (`reports/nautilus_v2_preflight.json`, `reports/nautilus_v5_parity.json`). Open positions at the end of the test span are force-closed as END_OF_WINDOW.
- Threshold selection is on each fold's validation window only; test folds are never used for fitting.
- Signal direction comes from the frozen SMC v4 rule; the LightGBM meta-label only gates entries.
- Results are research-only; a PASS verdict is not a promotion decision (manual activation only).
