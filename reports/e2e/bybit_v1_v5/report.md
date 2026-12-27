# SMC v4 → Bybit E2E run report

- generated (UTC): 2026-12-26T15:33:16.738199+00:00
- config: `smc_v4_bybit_e2e` v0.1.0, baseline `v4_1_frozen`, hash `e13f264635dd3d39`
- universe: BTCUSDT, ETHUSDT, BNBUSDT on BYBIT LINEAR (15m)
- data audit: PASS (0 errors)

## Pipeline stages (tutorial ch.4 mapping)

data audit → causal SMC/panel features → factor IC screen → candidate signals → triple-barrier net-R labels → walk-forward train/validation/test (purge + label maturity) → LightGBM meta-label → deterministic backtest B0/B1 → gates → registry/report

## Data & labels

- candidate envelope: 88704 (default-gate 10398, filled 76381, valid 76381, win rate 0.4007, mean net_r -0.0492)
- feature count: 58; factor IC rows: 58

## Walk-forward folds

| fold | val→test | gate(u_max,c_max) | train_n | val_n | test_cand | val_trades | threshold | val_EV_R |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 2023-10..2023-12 | (0.2,0.3) | 2739 | 474 | 510 | 20 | 0.55 | 0.0804 |
| 1 | 2024-01..2024-03 | (0.25,0.35) | 22644 | 3916 | 4642 | 335 | 0.45 | 0.0975 |
| 2 | 2024-04..2024-06 | (0.2,0.3) | 2739 | 452 | 567 | 27 | 0.55 | 0.4081 |
| 3 | 2024-07..2024-09 | (0.2,0.3) | 2694 | 500 | 557 | 51 | 0.55 | -0.0046 |
| 4 | 2024-10..2024-12 | (0.3,0.3) | 2778 | 497 | 575 | 25 | 0.55 | 0.7234 |
| 5 | 2025-01..2025-03 | (0.3,0.35) | 23429 | 4039 | 4291 | 524 | 0.45 | 0.0258 |
| 6 | 2025-04..2025-06 | (0.3,0.35) | 23945 | 3688 | 4498 | 30 | 0.55 | 0.5257 |
| 7 | 2025-07..2025-09 | (0.3,0.35) | 23666 | 3870 | 4629 | 2290 | 0.4 | -0.0789 |
| 8 | 2025-10..2025-12 | (0.25,0.35) | 23612 | 3946 | 4449 | 762 | 0.45 | -0.0692 |
| 9 | 2026-01..2026-03 | (0.25,0.35) | 23522 | 3854 | 4332 | 32 | 0.55 | 0.0512 |
| 10 | 2026-04..2026-06 | (0.25,0.35) | 23395 | 3738 | 4278 | 37 | 0.55 | 0.1809 |
| 11 | 2026-07..2026-09 | (0.3,0.35) | 23178 | 3680 | 4233 | 145 | 0.5 | 0.1169 |
| 12 | 2026-10..2026-12 | (0.3,0.35) | 22828 | 3582 | 3862 | 51 | 0.55 | 0.0774 |

## OOS backtest comparison (continuous test span)

| metric | B0 frozen SMC v4 | B1 LightGBM meta-label |
| --- | --- | --- |
| trades | 9809 | 1845 |
| win_rate | 0.4003 | 0.3967 |
| gross_pnl | 94254.6743 | 68908.4072 |
| fees | 190514.2023 | 127379.5109 |
| funding | 1679.3216 | 1999.8774 |
| net_pnl | -97938.8496 | -60470.9811 |
| net_expectancy | -9.9846 | -32.7756 |
| bootstrap_net_lcb | -16.6032 | -70.7335 |
| profit_factor | 0.9163 | 0.9227 |
| max_drawdown_pct | 0.9825 | 0.7147 |
| sharpe | -1.3428 | -1.2731 |
| avg_r | -0.0508 | -0.0607 |

### Gates

- B1 verdict: **REJECT**
- failed checks: ['net_expectancy_positive', 'profit_factor', 'max_drawdown_pct', 'bootstrap_net_lcb', 'bootstrap_month_lcb', 'sharpe', 'positive_fold_ratio']
  - `min_oos_trades`: value=1845 threshold=100
  - `net_expectancy_positive`: value=-32.77559948976473 threshold=0.0
  - `profit_factor`: value=0.9227429919722894 threshold=1.2
  - `max_drawdown_pct`: value=0.7147248033479342 threshold=0.2
  - `bootstrap_net_lcb`: value=-70.73350367059712 threshold=0.0
  - `bootstrap_month_lcb`: value=-67.94698730991796 threshold=0.0
  - `sharpe`: value=-1.2730731729645943 threshold=0.0
  - `positive_fold_ratio`: value=0.46153846153846156 threshold=0.5
  - `funding_complete`: value=0 threshold=0

### B0 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 3272 | 0.3991 | -12105.45 | -3.6997 |
| BTCUSDT | 3077 | 0.4007 | -62783.12 | -20.4040 |
| ETHUSDT | 3460 | 0.4012 | -23050.28 | -6.6619 |

### B0 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_LOSS | 5882 | 0.0000 | -1169459.67 |
| TP1_FALLBACK | 1994 | 1.0000 | 481554.89 |
| TP2 | 1933 | 1.0000 | 589965.93 |

### B1 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 688 | 0.3910 | -37484.39 | -54.4831 |
| BTCUSDT | 552 | 0.3986 | -11085.74 | -20.0829 |
| ETHUSDT | 605 | 0.4017 | -11900.85 | -19.6708 |

### B1 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_LOSS | 1113 | 0.0000 | -782724.86 |
| TP1_FALLBACK | 388 | 1.0000 | 354479.53 |
| TP2 | 344 | 1.0000 | 367774.35 |

## Honest caveats

- Bybit lake is OHLCV-only (15m/30m/1h/4h) + 8h funding; no L2/order-flow/ticks. Intrabar path is conservative (stop-loss first when SL/TP touch the same bar).
- Entry is a resting limit at close -/+ 0.20*ATR valid t+1..t+3; V5 exits: TP1 1.5R limit (maker, 30%), TP2 2.0R market (taker, remaining 70%), SL market (taker), TP1 fallback (taker at TP1 on first pullback after trading beyond TP1 without TP2); original SL stays in place after TP1 (no breakeven move). Bybit maker 2.0 bps / taker 5.5 bps; funding is charged on open positions at every settlement in [entry_close_ms, exit_close_ms) (long pays positive rates).
- Training/validation labels must mature before boundary - (purge + embargo) bars; test fold data is never used for fitting or threshold selection. A fold with insufficient validation trades abstains (no model-gated signals).
- baseline_id=v4_1_frozen is provenance only; u_max/c_max are non-frozen and re-selected per fold from the training window (matured labels, grid search; test never used). The last fold may be partial when walkforward.end clamps it.
- 15m bar-close simulator (no NautilusTrader on this host); open positions at the end of the test span are force-closed as END_OF_WINDOW.
- Threshold selection is on each fold's validation window only; test folds are never used for fitting.
- Signal direction comes from the frozen SMC v4 rule; the LightGBM meta-label only gates entries.
- Results are research-only; a PASS verdict is not a promotion decision (manual activation only).
