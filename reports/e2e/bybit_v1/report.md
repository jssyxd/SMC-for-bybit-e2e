# SMC v4 → Bybit E2E run report

- generated (UTC): 2026-12-26T14:49:01.795945+00:00
- config: `smc_v4_bybit_e2e` v0.1.0, baseline `v4_1_frozen`, hash `45b812efbe8f1407`
- universe: BTCUSDT, ETHUSDT, BNBUSDT on BYBIT LINEAR (15m)
- data audit: PASS (0 errors)

## Pipeline stages (tutorial ch.4 mapping)

data audit → causal SMC/panel features → factor IC screen → candidate signals → triple-barrier net-R labels → walk-forward train/validation/test (purge + label maturity) → LightGBM meta-label → deterministic backtest B0/B1 → gates → registry/report

## Data & labels

- candidates: 10398 (filled 9277, valid 9277, win rate 0.4096, mean net_r -0.1058)
- feature count: 58; factor IC rows: 58

## Walk-forward folds

| fold | val→test | train_n | val_n | test_cand | val_trades | threshold | val_EV_R |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 2023-10..2023-12 | 2754 | 483 | 517 | 24 | 0.55 | -0.0599 |
| 1 | 2024-01..2024-03 | 2798 | 451 | 500 | 259 | 0.4 | -0.0249 |
| 2 | 2024-04..2024-06 | 2773 | 452 | 567 | 64 | 0.5 | 0.3829 |
| 3 | 2024-07..2024-09 | 2728 | 500 | 557 | 297 | 0.4 | -0.2105 |
| 4 | 2024-10..2024-12 | 2778 | 497 | 575 | 44 | 0.55 | 0.4702 |
| 5 | 2025-01..2025-03 | 2814 | 516 | 471 | 25 | 0.6 | 0.0838 |
| 6 | 2025-04..2025-06 | 2916 | 425 | 483 | 227 | 0.4 | -0.2278 |
| 7 | 2025-07..2025-09 | 2851 | 430 | 517 | 105 | 0.5 | -0.0768 |
| 8 | 2025-10..2025-12 | 2827 | 465 | 512 | 114 | 0.45 | -0.1120 |
| 9 | 2026-01..2026-03 | 2840 | 448 | 557 | 56 | 0.5 | -0.0388 |
| 10 | 2026-04..2026-06 | 2782 | 498 | 515 | 33 | 0.55 | 0.1131 |
| 11 | 2026-07..2026-09 | 2784 | 449 | 543 | 84 | 0.5 | 0.1078 |
| 12 | 2026-10..2026-12 | 2720 | 478 | 422 | 82 | 0.5 | 0.2792 |

## OOS backtest comparison (continuous test span)

| metric | B0 frozen SMC v4 | B1 LightGBM meta-label |
| --- | --- | --- |
| trades | 4249 | 1216 |
| win_rate | 0.4130 | 0.4235 |
| gross_pnl | 33211.6099 | 47626.0713 |
| fees | 128688.1992 | 96444.5619 |
| funding | 1771.5470 | 1710.7054 |
| net_pnl | -97248.1363 | -50529.1960 |
| net_expectancy | -22.8873 | -41.5536 |
| bootstrap_net_lcb | -34.1695 | -82.6530 |
| profit_factor | 0.8590 | 0.8989 |
| max_drawdown_pct | 0.9745 | 0.5421 |
| sharpe | -1.6797 | -1.1968 |
| avg_r | -0.0933 | -0.0602 |

### Gates

- B1 verdict: **REJECT**
- failed checks: ['net_expectancy_positive', 'profit_factor', 'max_drawdown_pct', 'bootstrap_net_lcb', 'bootstrap_month_lcb', 'sharpe', 'positive_fold_ratio']
  - `min_oos_trades`: value=1216 threshold=100
  - `net_expectancy_positive`: value=-41.55361510288203 threshold=0.0
  - `profit_factor`: value=0.8989287781263973 threshold=1.2
  - `max_drawdown_pct`: value=0.5420943290906904 threshold=0.2
  - `bootstrap_net_lcb`: value=-82.65301204409715 threshold=0.0
  - `bootstrap_month_lcb`: value=-79.87957989653505 threshold=0.0
  - `sharpe`: value=-1.196827244970851 threshold=0.0
  - `positive_fold_ratio`: value=0.38461538461538464 threshold=0.5
  - `funding_complete`: value=0 threshold=0

### B0 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 1404 | 0.4202 | -7103.28 | -5.0593 |
| BTCUSDT | 1340 | 0.3985 | -53618.60 | -40.0139 |
| ETHUSDT | 1505 | 0.4193 | -36526.26 | -24.2699 |

### B0 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_BREAKEVEN | 398 | 1.0000 | 64309.71 |
| STOP_LOSS | 2494 | 0.0000 | -689588.81 |
| TP2 | 1357 | 1.0000 | 528030.97 |

### B1 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 480 | 0.4104 | -22509.85 | -46.8955 |
| BTCUSDT | 365 | 0.4356 | -18354.31 | -50.2858 |
| ETHUSDT | 371 | 0.4286 | -9665.04 | -26.0513 |

### B1 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_BREAKEVEN | 106 | 1.0000 | 39867.30 |
| STOP_LOSS | 701 | 0.0000 | -499936.53 |
| TP2 | 409 | 1.0000 | 409540.03 |

## Honest caveats

- Bybit lake is OHLCV-only (15m/30m/1h/4h) + 8h funding; no L2/order-flow/ticks. Intrabar path is conservative (stop-loss first when SL/TP touch the same bar).
- Entry is a resting limit at close -/+ 0.20*ATR valid t+1..t+3; exits are market/taker (Bybit maker 2.0 bps / taker 5.5 bps); funding is charged on open positions at every settlement in [entry_close_ms, exit_close_ms) (long pays positive rates).
- Training/validation labels must mature before boundary - (purge + embargo) bars; test fold data is never used for fitting or threshold selection. A fold with insufficient validation trades abstains (no model-gated signals).
- baseline_id=v4_1_frozen; exits are market/taker; the last fold may be partial when walkforward.end clamps it.
- 15m bar-close simulator (no NautilusTrader on this host); open positions at the end of the test span are force-closed as END_OF_WINDOW.
- Threshold selection is on each fold's validation window only; test folds are never used for fitting.
- Signal direction comes from the frozen SMC v4 rule; the LightGBM meta-label only gates entries.
- Results are research-only; a PASS verdict is not a promotion decision (manual activation only).
