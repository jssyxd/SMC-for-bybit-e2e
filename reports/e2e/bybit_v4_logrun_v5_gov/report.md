# SMC v4 → Bybit E2E run report

- generated (UTC): 2026-12-26T16:06:13.740085+00:00
- config: `smc_v4_bybit_e2e` v0.1.0, baseline `v4_log_run`, hash `40c141063c5b698b`
- universe: BTCUSDT, ETHUSDT, BNBUSDT on BYBIT LINEAR (15m)
- data audit: PASS (0 errors)

## Pipeline stages (tutorial ch.4 mapping)

data audit → causal SMC/panel features → factor IC screen → candidate signals → triple-barrier net-R labels → walk-forward train/validation/test (purge + label maturity) → LightGBM meta-label → deterministic backtest B0/B1 → gates → registry/report

## Data & labels

- candidate envelope: 106419 (default-gate 106419, filled 91893, valid 91893, win rate 0.4013, mean net_r -0.0919)
- feature count: 58; factor IC rows: 58

## Walk-forward folds

| fold | val→test | gate(u_max,c_max) | train_n | val_n | test_cand | val_trades | threshold | val_EV_R |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 2023-10..2023-12 | (0.2,0.3) | 2739 | 474 | 510 | 44 | 0.5 | -0.0479 |
| 1 | 2024-01..2024-03 | (0.25,0.35) | 22644 | 3916 | 4642 | 56 | 0.5 | 0.0142 |
| 2 | 2024-04..2024-06 | (0.2,0.3) | 2739 | 452 | 567 | 75 | 0.5 | 0.3633 |
| 3 | 2024-07..2024-09 | (0.2,0.3) | 2694 | 500 | 557 | 51 | 0.55 | -0.0984 |
| 4 | 2024-10..2024-12 | (0.3,0.3) | 2778 | 497 | 575 | 25 | 0.55 | 0.6646 |
| 5 | 2025-01..2025-03 | (0.3,0.35) | 23429 | 4039 | 4291 | 545 | 0.45 | 0.0155 |
| 6 | 2025-04..2025-06 | (0.3,0.35) | 23945 | 3688 | 4498 | 21 | 0.55 | 0.6786 |
| 7 | 2025-07..2025-09 | (0.3,0.35) | 23666 | 3870 | 4629 | 47 | 0.55 | 0.0806 |
| 8 | 2025-10..2025-12 | (0.25,0.35) | 23612 | 3946 | 4449 | 2166 | 0.4 | -0.1046 |
| 9 | 2026-01..2026-03 | (0.25,0.35) | 23522 | 3854 | 4332 | 2214 | 0.4 | -0.1258 |
| 10 | 2026-04..2026-06 | (0.25,0.35) | 23395 | 3738 | 4278 | 662 | 0.45 | 0.0344 |
| 11 | 2026-07..2026-09 | (0.3,0.35) | 23178 | 3680 | 4233 | 137 | 0.5 | 0.0563 |
| 12 | 2026-10..2026-12 | (0.3,0.35) | 22828 | 3582 | 3862 | 205 | 0.5 | -0.0476 |

## OOS backtest comparison (continuous test span)

| metric | B0 frozen SMC v4 | B1 LightGBM meta-label |
| --- | --- | --- |
| trades | 9805 | 2383 |
| win_rate | 0.3999 | 0.4020 |
| gross_pnl | 8654.1480 | 13399.3077 |
| fees | 107723.2239 | 94940.1953 |
| funding | 823.2462 | 1497.8959 |
| net_pnl | -99892.3221 | -83038.7835 |
| net_expectancy | -10.1879 | -34.8463 |
| bootstrap_net_lcb | -14.9216 | -54.5514 |
| profit_factor | 0.8477 | 0.8602 |
| max_drawdown_pct | 0.9989 | 0.8635 |
| sharpe | -1.9326 | -1.9988 |
| avg_r | -0.0948 | -0.0855 |

### Gates

- B1 verdict: **REJECT**
- failed checks: ['net_expectancy_positive', 'profit_factor', 'max_drawdown_pct', 'bootstrap_net_lcb', 'bootstrap_month_lcb', 'sharpe', 'positive_fold_ratio']
  - `min_oos_trades`: value=2383 threshold=100
  - `net_expectancy_positive`: value=-34.84632124059163 threshold=0.0
  - `profit_factor`: value=0.8602152516358186 threshold=1.2
  - `max_drawdown_pct`: value=0.8635119243777816 threshold=0.2
  - `bootstrap_net_lcb`: value=-54.55138427891066 threshold=0.0
  - `bootstrap_month_lcb`: value=-62.54540513062326 threshold=0.0
  - `sharpe`: value=-1.998773480670677 threshold=0.0
  - `positive_fold_ratio`: value=0.38461538461538464 threshold=0.5
  - `funding_complete`: value=0 threshold=0

### B0 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 3272 | 0.3991 | -14131.84 | -4.3190 |
| BTCUSDT | 3073 | 0.3993 | -52734.16 | -17.1605 |
| ETHUSDT | 3460 | 0.4012 | -33026.32 | -9.5452 |

### B0 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_LOSS | 5884 | 0.0000 | -655734.77 |
| TP1 | 68 | 1.0000 | 44.33 |
| TP1_FALLBACK | 1954 | 1.0000 | 221922.86 |
| TP2 | 1899 | 1.0000 | 333875.27 |

### B1 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 848 | 0.4045 | -27261.65 | -32.1482 |
| BTCUSDT | 738 | 0.4133 | -27778.79 | -37.6406 |
| ETHUSDT | 797 | 0.3890 | -27998.35 | -35.1297 |

### B1 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_LOSS | 1425 | 0.0000 | -594047.52 |
| TP1_FALLBACK | 477 | 1.0000 | 219361.19 |
| TP2 | 481 | 1.0000 | 291647.55 |

## Honest caveats

- Bybit lake is OHLCV-only (15m/30m/1h/4h) + 8h funding; no L2/order-flow/ticks. Intrabar path is conservative (stop-loss first when SL/TP touch the same bar).
- Entry is a resting limit at close -/+ 0.20*ATR valid t+1..t+3; V5 exits: TP1 1.5R limit (maker, 30%), TP2 2.0R market (taker, remaining 70%), SL market (taker), TP1 fallback (taker at TP1 on first pullback after trading beyond TP1 without TP2); original SL stays in place after TP1 (no breakeven move). Bybit maker 2.0 bps / taker 5.5 bps; funding is charged on open positions at every settlement in [entry_close_ms, exit_close_ms) (long pays positive rates).
- Training/validation labels must mature before boundary - (purge + embargo) bars; test fold data is never used for fitting or threshold selection. A fold with insufficient validation trades abstains (no model-gated signals).
- baseline_id=v4_log_run is provenance only; u_max/c_max are non-frozen and re-selected per fold from the training window (matured labels, grid search; test never used). The last fold may be partial when walkforward.end clamps it.
- 15m bar-close simulator (no NautilusTrader on this host); open positions at the end of the test span are force-closed as END_OF_WINDOW.
- Threshold selection is on each fold's validation window only; test folds are never used for fitting.
- Signal direction comes from the frozen SMC v4 rule; the LightGBM meta-label only gates entries.
- Results are research-only; a PASS verdict is not a promotion decision (manual activation only).
