# SMC v4 → Bybit E2E run report

- generated (UTC): 2026-12-26T14:50:00.926296+00:00
- config: `smc_v4_bybit_e2e` v0.1.0, baseline `v4_log_run`, hash `6382f3f851105142`
- universe: BTCUSDT, ETHUSDT, BNBUSDT on BYBIT LINEAR (15m)
- data audit: PASS (0 errors)

## Pipeline stages (tutorial ch.4 mapping)

data audit → causal SMC/panel features → factor IC screen → candidate signals → triple-barrier net-R labels → walk-forward train/validation/test (purge + label maturity) → LightGBM meta-label → deterministic backtest B0/B1 → gates → registry/report

## Data & labels

- candidates: 106419 (filled 91893, valid 91893, win rate 0.4035, mean net_r -0.1169)
- feature count: 58; factor IC rows: 58

## Walk-forward folds

| fold | val→test | train_n | val_n | test_cand | val_trades | threshold | val_EV_R |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 2023-10..2023-12 | 27165 | 4745 | 5348 | 20 | 0.6 | 0.7838 |
| 1 | 2024-01..2024-03 | 27438 | 4660 | 5498 | 85 | 0.5 | -0.0546 |
| 2 | 2024-04..2024-06 | 27501 | 4808 | 5412 | 1892 | 0.4 | -0.1132 |
| 3 | 2024-07..2024-09 | 27762 | 4739 | 5505 | 391 | 0.45 | -0.0430 |
| 4 | 2024-10..2024-12 | 27963 | 4782 | 5525 | 23 | 0.55 | 0.5945 |
| 5 | 2025-01..2025-03 | 28154 | 4804 | 5157 | 2313 | 0.4 | -0.0447 |
| 6 | 2025-04..2025-06 | 28616 | 4436 | 5343 | 27 | 0.55 | 0.1669 |
| 7 | 2025-07..2025-09 | 28283 | 4592 | 5475 | 2951 | 0.4 | -0.1106 |
| 8 | 2025-10..2025-12 | 28209 | 4695 | 5286 | 25 | 0.55 | 0.6503 |
| 9 | 2026-01..2026-03 | 28105 | 4605 | 5210 | 2726 | 0.4 | -0.1206 |
| 10 | 2026-04..2026-06 | 27958 | 4517 | 5198 | 42 | 0.55 | 0.1519 |
| 11 | 2026-07..2026-09 | 27697 | 4492 | 5111 | 136 | 0.5 | -0.0130 |
| 12 | 2026-10..2026-12 | 27392 | 4341 | 4634 | 50 | 0.55 | 0.0418 |

## OOS backtest comparison (continuous test span)

| metric | B0 frozen SMC v4 | B1 LightGBM meta-label |
| --- | --- | --- |
| trades | 12247 | 3462 |
| win_rate | 0.4030 | 0.4090 |
| gross_pnl | -25717.0471 | 29160.3953 |
| fees | 73715.9633 | 118941.3489 |
| funding | 556.6070 | 1380.2961 |
| net_pnl | -99989.6174 | -91161.2497 |
| net_expectancy | -8.1644 | -26.3320 |
| bootstrap_net_lcb | -10.8276 | -40.9459 |
| profit_factor | 0.7658 | 0.8702 |
| max_drawdown_pct | 0.9999 | 0.9235 |
| sharpe | -2.7003 | -2.2270 |
| avg_r | -0.1139 | -0.0929 |

### Gates

- B1 verdict: **REJECT**
- failed checks: ['net_expectancy_positive', 'profit_factor', 'max_drawdown_pct', 'bootstrap_net_lcb', 'bootstrap_month_lcb', 'sharpe', 'positive_fold_ratio']
  - `min_oos_trades`: value=3462 threshold=100
  - `net_expectancy_positive`: value=-26.331961195536838 threshold=0.0
  - `profit_factor`: value=0.8702088978295573 threshold=1.2
  - `max_drawdown_pct`: value=0.9234856612546998 threshold=0.2
  - `bootstrap_net_lcb`: value=-40.94589237334671 threshold=0.0
  - `bootstrap_month_lcb`: value=-43.43202212625659 threshold=0.0
  - `sharpe`: value=-2.2269910637965444 threshold=0.0
  - `positive_fold_ratio`: value=0.07692307692307693 threshold=0.5
  - `funding_complete`: value=0 threshold=0

### B0 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 4364 | 0.3957 | -46393.21 | -10.6309 |
| BTCUSDT | 3410 | 0.4082 | -29177.95 | -8.5566 |
| ETHUSDT | 4473 | 0.4060 | -24418.45 | -5.4591 |

### B0 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_BREAKEVEN | 1048 | 1.0000 | 36692.35 |
| STOP_LOSS | 7312 | 0.0000 | -426925.66 |
| TP1 | 463 | 1.0000 | 207.23 |
| TP2 | 3424 | 1.0000 | 290036.47 |

### B1 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 1185 | 0.4186 | -34329.80 | -28.9703 |
| BTCUSDT | 1113 | 0.4070 | -23592.23 | -21.1970 |
| ETHUSDT | 1164 | 0.4012 | -33239.21 | -28.5560 |

### B1 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_BREAKEVEN | 327 | 1.0000 | 69271.18 |
| STOP_LOSS | 2046 | 0.0000 | -702369.02 |
| TP2 | 1089 | 1.0000 | 541936.60 |

## Honest caveats

- Bybit lake is OHLCV-only (15m/30m/1h/4h) + 8h funding; no L2/order-flow/ticks. Intrabar path is conservative (stop-loss first when SL/TP touch the same bar).
- Entry is a resting limit at close -/+ 0.20*ATR valid t+1..t+3; exits are market/taker (Bybit maker 2.0 bps / taker 5.5 bps); funding is charged on open positions at every settlement in [entry_close_ms, exit_close_ms) (long pays positive rates).
- Training/validation labels must mature before boundary - (purge + embargo) bars; test fold data is never used for fitting or threshold selection. A fold with insufficient validation trades abstains (no model-gated signals).
- baseline_id=v4_log_run; exits are market/taker; the last fold may be partial when walkforward.end clamps it.
- 15m bar-close simulator (no NautilusTrader on this host); open positions at the end of the test span are force-closed as END_OF_WINDOW.
- Threshold selection is on each fold's validation window only; test folds are never used for fitting.
- Signal direction comes from the frozen SMC v4 rule; the LightGBM meta-label only gates entries.
- Results are research-only; a PASS verdict is not a promotion decision (manual activation only).
