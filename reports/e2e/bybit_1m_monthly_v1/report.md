# SMC v4 → Bybit E2E run report

- generated (UTC): 2026-12-26T17:08:48.556755+00:00
- config: `smc_v4_bybit_e2e` v0.1.0, baseline `v4_1_frozen`, hash `5e1a1b51c5a837c3`
- universe: BTCUSDT, ETHUSDT, BNBUSDT on BYBIT LINEAR (15m)
- data audit: PASS (0 errors)

## Pipeline stages (tutorial ch.4 mapping)

data audit → causal SMC/panel features → factor IC screen → candidate signals → triple-barrier net-R labels → walk-forward train/validation/test (purge + label maturity) → LightGBM meta-label → deterministic backtest B0/B1 → gates → registry/report

## Data & labels

- candidate envelope: 88704 (default-gate 10398, filled 76381, valid 76381, win rate 0.4035, mean net_r -0.1005)
- feature count: 58; factor IC rows: 58

## Walk-forward folds

| fold | val→test | gate(u_max,c_max) | train_n | val_n | test_cand | val_trades | threshold | val_EV_R |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 2024-01..2024-01 | (0.2,0.3) | 2774 | 446 | 174 | 81 | 0.5 | 0.1369 |
| 1 | 2024-02..2024-02 | (0.25,0.35) | 22616 | 4070 | 1473 | 23 | 0.55 | 0.1177 |
| 2 | 2024-03..2024-03 | (0.2,0.3) | 2738 | 464 | 178 | 35 | 0.55 | 0.0956 |
| 3 | 2024-04..2024-04 | (0.3,0.35) | 22773 | 4043 | 1411 | 126 | 0.5 | -0.0087 |
| 4 | 2024-05..2024-05 | (0.3,0.3) | 2760 | 450 | 198 | 99 | 0.5 | 0.1941 |
| 5 | 2024-06..2024-06 | (0.3,0.35) | 22871 | 3970 | 1600 | 23 | 0.55 | 0.0266 |
| 6 | 2024-07..2024-07 | (0.3,0.35) | 23063 | 3969 | 1510 | 35 | 0.55 | 0.5063 |
| 7 | 2024-08..2024-08 | (0.3,0.35) | 23003 | 4071 | 1605 | 24 | 0.6 | 1.0168 |
| 8 | 2024-09..2024-09 | (0.3,0.35) | 23126 | 4114 | 1464 | 54 | 0.55 | 0.4323 |
| 9 | 2024-10..2024-10 | (0.3,0.35) | 23248 | 3963 | 1526 | 83 | 0.5 | 0.4555 |
| 10 | 2024-11..2024-11 | (0.3,0.35) | 23292 | 3970 | 1569 | 28 | 0.55 | 0.3460 |
| 11 | 2024-12..2024-12 | (0.3,0.35) | 23481 | 3926 | 1557 | 100 | 0.5 | 0.1268 |
| 12 | 2025-01..2025-01 | (0.3,0.35) | 23429 | 4039 | 1477 | 95 | 0.5 | 0.0369 |
| 13 | 2025-02..2025-02 | (0.3,0.3) | 2883 | 461 | 148 | 92 | 0.5 | -0.0698 |
| 14 | 2025-03..2025-03 | (0.3,0.35) | 23771 | 3752 | 1467 | 164 | 0.5 | -0.0565 |
| 15 | 2025-04..2025-04 | (0.3,0.35) | 23945 | 3688 | 1538 | 27 | 0.55 | 0.2574 |
| 16 | 2025-05..2025-05 | (0.3,0.35) | 23912 | 3768 | 1551 | 97 | 0.5 | 0.2348 |
| 17 | 2025-06..2025-06 | (0.3,0.35) | 23683 | 3933 | 1409 | 124 | 0.5 | 0.0968 |
| 18 | 2025-07..2025-07 | (0.3,0.35) | 23666 | 3870 | 1585 | 71 | 0.55 | 0.1881 |
| 19 | 2025-08..2025-08 | (0.3,0.35) | 23769 | 3895 | 1528 | 682 | 0.45 | -0.1023 |
| 20 | 2025-09..2025-09 | (0.3,0.35) | 23756 | 3857 | 1516 | 2155 | 0.4 | -0.1519 |
| 21 | 2025-10..2025-10 | (0.25,0.35) | 23612 | 3946 | 1514 | 182 | 0.5 | -0.0828 |
| 22 | 2025-11..2025-11 | (0.25,0.35) | 23589 | 3892 | 1470 | 32 | 0.55 | -0.1073 |
| 23 | 2025-12..2025-12 | (0.25,0.35) | 23610 | 3876 | 1465 | 26 | 0.55 | -0.0130 |
| 24 | 2026-01..2026-01 | (0.25,0.35) | 23522 | 3854 | 1555 | 2248 | 0.4 | -0.1222 |
| 25 | 2026-02..2026-02 | (0.25,0.35) | 23603 | 3904 | 1332 | 2417 | 0.4 | -0.1304 |
| 26 | 2026-03..2026-03 | (0.2,0.3) | 2782 | 503 | 187 | 45 | 0.55 | 0.0635 |
| 27 | 2026-04..2026-04 | (0.25,0.35) | 23395 | 3738 | 1366 | 677 | 0.45 | 0.0047 |
| 28 | 2026-05..2026-05 | (0.25,0.35) | 23443 | 3559 | 1415 | 108 | 0.5 | 0.0381 |
| 29 | 2026-06..2026-06 | (0.25,0.35) | 23203 | 3609 | 1497 | 1857 | 0.4 | -0.0563 |
| 30 | 2026-07..2026-07 | (0.25,0.35) | 23173 | 3680 | 1412 | 142 | 0.5 | -0.0054 |
| 31 | 2026-08..2026-08 | (0.25,0.35) | 23030 | 3695 | 1404 | 101 | 0.5 | 0.0403 |
| 32 | 2026-09..2026-09 | (0.25,0.35) | 22874 | 3677 | 1411 | 1996 | 0.4 | -0.0327 |
| 33 | 2026-10..2026-10 | (0.25,0.35) | 22823 | 3577 | 1401 | 39 | 0.55 | 0.0028 |
| 34 | 2026-11..2026-11 | (0.25,0.35) | 22760 | 3559 | 1455 | 33 | 0.6 | 0.6393 |
| 35 | 2026-12..2026-12 | (0.25,0.35) | 22799 | 3618 | 1003 | 67 | 0.55 | 0.5252 |

## OOS backtest comparison (continuous test span)

| metric | B0 frozen SMC v4 | B1 LightGBM meta-label |
| --- | --- | --- |
| trades | 10730 | 1871 |
| win_rate | 0.4013 | 0.4137 |
| gross_pnl | 18831.3519 | 58344.4613 |
| fees | 116887.9891 | 124340.5850 |
| funding | 1888.0048 | 2423.7293 |
| net_pnl | -99944.6419 | -68419.8530 |
| net_expectancy | -9.3145 | -36.5686 |
| bootstrap_net_lcb | -13.7135 | -71.2943 |
| profit_factor | 0.8606 | 0.9049 |
| max_drawdown_pct | 0.9995 | 0.8024 |
| sharpe | -1.9874 | -1.3983 |
| avg_r | -0.1033 | -0.0748 |

### Gates

- B1 verdict: **REJECT**
- failed checks: ['net_expectancy_positive', 'profit_factor', 'max_drawdown_pct', 'bootstrap_net_lcb', 'bootstrap_month_lcb', 'sharpe', 'positive_fold_ratio']
  - `min_oos_trades`: value=1871 threshold=100
  - `net_expectancy_positive`: value=-36.568601279667696 threshold=0.0
  - `profit_factor`: value=0.904850150923296 threshold=1.2
  - `max_drawdown_pct`: value=0.8023647546679576 threshold=0.2
  - `bootstrap_net_lcb`: value=-71.29426789292404 threshold=0.0
  - `bootstrap_month_lcb`: value=-85.50176734797915 threshold=0.0
  - `sharpe`: value=-1.3982938531706743 threshold=0.0
  - `positive_fold_ratio`: value=0.4 threshold=0.5
  - `funding_complete`: value=0 threshold=0

### B0 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 3610 | 0.3950 | -32855.00 | -9.1011 |
| BTCUSDT | 3298 | 0.4060 | -40020.85 | -12.1349 |
| ETHUSDT | 3822 | 0.4032 | -27068.79 | -7.0824 |

### B0 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_LOSS | 6424 | 0.0000 | -716774.18 |
| TP1 | 161 | 1.0000 | 87.81 |
| TP1_FALLBACK | 3289 | 1.0000 | 465109.59 |
| TP2 | 856 | 1.0000 | 151632.14 |

### B1 attribution by symbol

| symbol | trades | win_rate | net_pnl | net_expectancy |
| --- | --- | --- | --- | --- |
| BNBUSDT | 659 | 0.3763 | -66393.40 | -100.7487 |
| BTCUSDT | 559 | 0.4240 | -34945.15 | -62.5137 |
| ETHUSDT | 653 | 0.4426 | 32918.69 | 50.4115 |

### B1 attribution by exit reason

| exit_reason | trades | win_rate | net_pnl |
| --- | --- | --- | --- |
| STOP_LOSS | 1097 | 0.0000 | -719074.74 |
| TP1_FALLBACK | 612 | 1.0000 | 504605.92 |
| TP2 | 162 | 1.0000 | 146048.97 |

## Honest caveats

- Bybit lake is OHLCV-only (15m/30m/1h/4h) + 8h funding; no L2/order-flow/ticks. Intrabar path is conservative (stop-loss first when SL/TP touch the same bar).
- Entry is a resting limit at close -/+ 0.20*ATR valid t+1..t+3; V5 exits: TP1 1.5R limit (maker, 30%), TP2 2.0R market (taker, remaining 70%), SL market (taker), TP1 fallback (taker at TP1 on first pullback after trading beyond TP1 without TP2); original SL stays in place after TP1 (no breakeven move). Bybit maker 2.0 bps / taker 5.5 bps; funding is charged on open positions at every settlement in [entry_close_ms, exit_close_ms) (long pays positive rates).
- Training/validation labels must mature before boundary - (purge + embargo) bars; test fold data is never used for fitting or threshold selection. A fold with insufficient validation trades abstains (no model-gated signals).
- Execution path: 1m; 1m mode uses 1m OHLCV + 1m mark staging from the research backfill (never holdout); funding settlements use real ts_event cadence per symbol.
- baseline_id=v4_1_frozen is provenance only; u_max/c_max are non-frozen and re-selected per fold from the training window (matured labels, grid search; test never used). Selection validation is monthly nested IS/OOS with lookback windows T-2..T-32 (weight 1.0), T-33..T-93 (0.5), T-2..T-730 (0.2; additive overlap); labels must mature before T-2 days. The last fold may be partial when walkforward.end clamps it.
- execution timeframe: `1m` (signal/features 15m); labels/simulator/backtest use the configured execution bars; 1m mode uses 1m mark close for funding. NautilusTrader v2 parity is verified separately (`reports/nautilus_v2_preflight.json`, `reports/nautilus_v5_parity.json`). Open positions at the end of the test span are force-closed as END_OF_WINDOW.
- Threshold selection is on each fold's validation window only; test folds are never used for fitting.

## Monthly nested selection validation (u_max/c_max)

- method: `monthly_weighted_lookback_nested_is_oos`; folds=36, selected=36, fallback=0; exclude recent days=2, IS day<=15
- windows: window1 [T-32d,T-2d) w=1.0, window2 [T-93d,T-33d) w=0.5, window3 [T-730d,T-2d) w=0.2 (additive on overlap)
- aggregate nested DSR: 0.0 (observed SR 0.9277533951706958, benchmark 5.926701535844078, n_trials=27, n_periods=36)
- aggregate nested PBO: 0.0 (splits=70, blocks=8, n_trials=27, median OOS rank=21.5)
- aggregate outer-test monthly DSR: 3.1217073156453168e-06 (observed SR -0.018162270410203483, benchmark 0.7477042532511696, n_trials=24, n_periods=36)
- aggregate outer-test monthly PBO: 0.5714285714285714 (splits=70, blocks=8, n_trials=24, median OOS rank=6.5)

### Monthly slice secondary validation (net PnL / win rate / max DD)

| slice_month | B0 trades | B0 net PnL | B0 win | B0 maxDD% | B1 trades | B1 net PnL | B1 win | B1 maxDD% |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2024-01 | 117 | 1864.77 | 0.4444 | 21.73 | 40 | 5593.00 | 0.5000 | 5.50 |
| 2024-02 | 334 | -32074.79 | 0.3802 | 39.77 | 0 | 0.00 | 0.0000 | 0.00 |
| 2024-03 | 126 | -6089.81 | 0.4127 | 8.43 | 16 | -5315.72 | 0.3125 | 6.39 |
| 2024-04 | 369 | -16711.36 | 0.4038 | 27.08 | 34 | 6301.71 | 0.5000 | 4.90 |
| 2024-05 | 124 | -15743.58 | 0.2903 | 16.41 | 31 | -2442.59 | 0.4194 | 6.43 |
| 2024-06 | 315 | -7390.18 | 0.3905 | 9.28 | 8 | 1663.21 | 0.5000 | 2.66 |
| 2024-07 | 371 | -93.74 | 0.4394 | 7.93 | 12 | -249.25 | 0.5000 | 4.97 |
| 2024-08 | 373 | 8597.26 | 0.4692 | 3.49 | 11 | 11567.76 | 0.8182 | 1.15 |
| 2024-09 | 353 | -11734.57 | 0.3541 | 13.37 | 2 | 701.56 | 0.5000 | 1.32 |
| 2024-10 | 335 | -2040.28 | 0.4269 | 5.25 | 12 | 5138.33 | 0.5833 | 3.92 |
| 2024-11 | 400 | 1429.05 | 0.4375 | 2.91 | 2 | 1078.92 | 0.5000 | 0.63 |
| 2024-12 | 383 | -5802.27 | 0.3890 | 7.54 | 28 | -811.86 | 0.4286 | 11.07 |
| 2025-01 | 342 | -3573.81 | 0.3918 | 4.73 | 29 | -10138.69 | 0.3103 | 12.45 |
| 2025-02 | 103 | -1503.81 | 0.3689 | 2.43 | 26 | 11367.29 | 0.5769 | 4.03 |
| 2025-03 | 369 | -1244.33 | 0.4228 | 3.75 | 34 | 4066.72 | 0.5000 | 7.06 |
| 2025-04 | 305 | -3491.77 | 0.3246 | 3.60 | 2 | 3645.19 | 1.0000 | 0.00 |
| 2025-05 | 358 | 335.14 | 0.4553 | 0.72 | 36 | 9931.14 | 0.5556 | 5.48 |
| 2025-06 | 293 | -1135.85 | 0.3891 | 1.22 | 33 | -13364.16 | 0.3333 | 15.55 |
| 2025-07 | 334 | -724.38 | 0.4072 | 1.18 | 19 | 1397.97 | 0.5263 | 6.15 |
| 2025-08 | 334 | -816.12 | 0.3772 | 1.14 | 121 | -23145.14 | 0.3636 | 27.52 |
| 2025-09 | 308 | -532.67 | 0.3994 | 0.55 | 230 | -31735.09 | 0.3522 | 33.86 |
| 2025-10 | 352 | -196.68 | 0.4176 | 0.37 | 43 | -4818.16 | 0.3953 | 9.02 |
| 2025-11 | 337 | -533.68 | 0.3501 | 0.59 | 13 | -1682.05 | 0.3077 | 2.85 |
| 2025-12 | 319 | -213.47 | 0.3699 | 0.37 | 9 | -1603.98 | 0.3333 | 3.69 |
| 2026-01 | 316 | -73.79 | 0.4209 | 0.15 | 233 | -8940.26 | 0.4163 | 17.68 |
| 2026-02 | 326 | -129.15 | 0.3926 | 0.21 | 226 | -5761.12 | 0.4204 | 15.53 |
| 2026-03 | 112 | -74.46 | 0.3571 | 0.08 | 14 | -3519.99 | 0.2143 | 3.73 |
| 2026-04 | 312 | -60.93 | 0.4103 | 0.08 | 62 | -234.81 | 0.4516 | 2.15 |
| 2026-05 | 290 | -43.70 | 0.4034 | 0.06 | 23 | -2246.13 | 0.3478 | 4.03 |
| 2026-06 | 368 | 34.96 | 0.4647 | 0.06 | 246 | -1006.22 | 0.4431 | 13.48 |
| 2026-07 | 303 | -67.19 | 0.3894 | 0.07 | 21 | -2479.85 | 0.3810 | 3.10 |
| 2026-08 | 269 | -27.20 | 0.3903 | 0.04 | 43 | -986.65 | 0.3953 | 5.02 |
| 2026-09 | 287 | -42.76 | 0.3589 | 0.04 | 197 | -11601.81 | 0.3706 | 11.60 |
| 2026-10 | 279 | -19.01 | 0.4050 | 0.02 | 6 | -622.67 | 0.3333 | 1.03 |
| 2026-11 | 271 | -17.79 | 0.3875 | 0.02 | 6 | 1335.77 | 0.6667 | 0.33 |
| 2026-12 | 243 | -2.70 | 0.4280 | 0.01 | 3 | 497.77 | 0.6667 | 0.33 |
- B0 monthly summary: active=36/36, positive=5 (0.1389), net_sum=-99944.64, worst=2024-02:-32074.79, best=2024-08:8597.26, overall maxDD%=99.95
- B1 monthly summary: active=35/36, positive=14 (0.4000), net_sum=-68419.85, worst=2025-09:-31735.09, best=2024-08:11567.76, overall maxDD%=80.24
- Signal direction comes from the frozen SMC v4 rule; the LightGBM meta-label only gates entries.
- Results are research-only; a PASS verdict is not a promotion decision (manual activation only).
