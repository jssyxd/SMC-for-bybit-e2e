# 03 — Bybit data audit + SMC_v4 code migration scout

Scope: read-only audit of `/home/da/iflow/database` (Bybit governed/raw/funding lake) and read-only scout of
`SMC_v4` (main @ `3dd901a`), `/home/da/iflow/SMC_v5_for_BYBIT` (main @ `76f3f86`),
`/home/da/iflow/SMC-E2E/SMC-E2E` (`e2e-v1` @ `94ab17f`). No repo/lake files edited; no backtests/training run.
Runtime used: `/home/da/miniconda3/envs/rdagent/bin/python` (Python 3.10; pandas 2.3.3, numpy 2.2.6,
pyarrow 25.0.1, sklearn 1.7.2, lightgbm 4.7.0, torch 2.14.1+cpu, scipy 1.15.3, matplotlib 3.10.9, pyyaml 6.0.5,
requests 2.34.2, **pytest 9.2.0**; **polars MISSING, nautilus_trader MISSING**).

## 1. Governed Bybit OHLCV audit (measured directly from parquet, 2026-12-26)

Path: `/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/bybit_perpetuals/<SYM>/<tf>/<SYM>_<tf>.parquet`.
Schema (all 16 files): `timestamp:int64` (UTC ms), `datetime:string`, `open/high/low/close/volume/quote_volume:float64`.
Timestamps are **bar open** (left-open), confirmed by the ingest header docstring
(`/home/da/iflow/database/02_pipeline_engine/bybit_kline_pipeline/ingest_bybit_ohlcv.py:15` "left-open bar time;
completed bars only (open_time + timeframe <= fetch_time)") and the public
`audit_report_bybit_linear_ohlcv.json` (`"alignment_rule": "left_open_time"`).

BTCUSDT / ETHUSDT / BNBUSDT (and SOLUSDT) are byte-for-byte identical in shape/timing:

| TF | rows | min timestamp (UTC) | max timestamp = open of last bar (UTC) | last bar close (UTC) | dup | monotonic | envelope | pos price | non-neg vol | grid align | gaps/missing |
|---|---:|---|---|---|---:|---|---:|---:|---:|---:|---|
| 15m | 175,493 | 2021-12-21 19:30 | 2026-12-23 20:30 | 2026-12-23 20:45 | 0 | yes | 0 | 0 | 0 | all % step | 0 / 0 |
| 30m | 87,647 | 2021-12-21 19:30 | 2026-12-21 18:30 | 2026-12-21 19:00 | 0 | yes | 0 | 0 | 0 | all % step | 0 / 0 |
| 1h | 43,843 | 2021-12-21 20:00 | 2026-12-22 14:00 | 2026-12-22 15:00 | 0 | yes | 0 | 0 | 0 | all % step | 0 / 0 |
| 4h | 10,960 | 2021-12-21 20:00 | 2026-12-22 08:00 | 2026-12-22 12:00 | 0 | yes | 0 | 0 | 0 | all % step | 0 / 0 |

All invariants were recomputed directly (not copied from audit JSON): high ≥ max(open,close), low ≤ min(open,close),
high ≥ low, all OHLC > 0, volume ≥ 0, no duplicate/non-monotonic timestamps, differences multiples of the bar step.
Expected bar counts from min→max match the row counts exactly; no missing bars. **Data is not fresh to today
(2026-12-26):** 15m last closed bar is 2026-12-23 20:45 UTC; funding last settlement is 2026-12-24 16:00 UTC.
Freshness is non-uniform across TFs: 30m stops at 2026-12-21 18:30 (2 days older than 15m); 1h/4h stop 2026-12-22.

SOLUSDT exists with identical coverage but is **out of scope** per task (universe → BTC/ETH/BNB).

## 2. Raw layer + manifest + governance artifacts verification

Raw layout: `01_raw_lake/bybit/linear/<SYM>/<tf>/<SYM>_<tf>_raw.jsonl.gz` + `_raw_meta.json` (row arrays
`[ts_ms, open, high, low, close, volume, quote_volume]` as strings). All 3 symbols × 4 TFs exist with:
pages 176 / 88 / 44 / 11, raw_rows 175,296 / 87,648 / 43,824 / 10,956, fetched 2026-12-21T19:27:38Z–19:32:02Z,
requested range 2021-12-21T19:27:30Z → 2026-12-21T19:27:30Z (`*_raw_meta.json`).

Cross-check raw JSONL vs current governed parquet (all values compared on overlapping timestamps):

| TF | raw rows | governed rows | raw-only ts | governed-only ts | value differences on overlap |
|---|---:|---:|---:|---:|---|
| 15m | 175,296 | 175,493 | 0 | 197 | 1 bar: 2026-12-21 19:15 differs |
| 30m | 87,648 | 87,647 | 1 (2026-12-21 19:00) | 0 | none on overlap |
| 1h | 43,824 | 43,843 | 0 | 19 | none |
| 4h | 10,956 | 10,960 | 0 | 4 | none |

- **Single partial-bar artifact:** raw 15m last bar `1797880500000` (2026-12-21 19:15) was captured at 19:27–19:29Z
  before its 19:30Z close: raw `low=44710.4 close=44745.4 volume=340.869` vs governed (finalized) `low=44703.5
  close=44725.5 volume=392.423`. The original ingest dropped this incomplete bar (audit: `incomplete_dropped: 1`,
  governed rows 175,295 through 19:00); a later refresh re-fetched it finalized. Any rebuild from raw must drop the
  last incomplete bar (`open_time + tf <= fetch_time`, ingest rule) — do not treat raw as authoritative for that bar.
- **Raw is stale and no longer the source of the governed files:** governed 15m/funding were extended on
  2026-12-24/25 by `/home/da/iflow/tmpSMC_BYBIT_GROK_AUTOresearch/daily_cycle/tools/refresh_bybit_data.py`
  (`refresh_klines` appends directly to the governed 15m parquet and `refresh_funding` appends funding; it never
  writes raw jsonl/meta, `defects.json`, audit report, or manifest). 1h/4h governed mtimes are 2026-12-22 23:39
  (source script not found among inspected tools). 30m was never refreshed after the initial 2026-12-21 ingest.
- **Manifest is stale:** `03_governed_lake/v2_parquet_lake/manifest/manifest.json` (`last_updated`
  2026-12-21T19:27:30Z, file mtime 2026-12-22 03:33) still records for BTC/ETH/BNB/SOL: 15m rows=175,295 end
  2026-12-21T19:00Z; 30m rows=87647 end 18:30Z; 1h rows=43823 end 18:00Z; 4h rows=10955 end 12:00Z. These no
  longer match disk (current 175,493 / 87,647 / 43,843 / 10,960). Catalog entry at `manifest.json:690` is
  `crypto_perpetuals_bybit` with `audit_report: reports/audit_report_bybit_linear_ohlcv.json`.
- **Audit report / defects are stale for the same reason:** `reports/audit_report_bybit_linear_ohlcv.json`
  (`generated_at_utc` 2026-12-21T19:27:30Z, `overall_verdict: PASS`) and each symbol's `defects.json` describe the
  2026-12-21 snapshot (0 gaps, 0 missing), not the refreshed files. Direct re-audit above still shows PASS.
  Recommendation: rebuild manifest/audit/defects from disk or pin content hashes in E2E rather than trusting the
  manifest row counts.

## 3. Funding audit (`03_governed_lake/v2_parquet_lake/crypto/funding_rate_bybit/`)

Schema: `ts_event:int64` (UTC ms settlement time), `funding_interval_hours:int` (8), `funding_rate:float`.
All symbols on the 00:00 / 08:00 / 16:00 UTC 8h grid, strictly monotonic, 0 duplicates, 0 gaps, 0 NaNs.

| Symbol | rows | start UTC | end UTC | interval | gaps | min rate | max rate |
|---|---:|---|---|---|---:|---:|---:|
| BTCUSDT | 5,490 | 2021-12-21 00:00 | 2026-12-24 16:00 | 8h | 0 | -0.00090728 | 0.00112788 |
| ETHUSDT | 5,490 | 2021-12-21 00:00 | 2026-12-24 16:00 | 8h | 0 | -0.00330495 | 0.00097166 |
| BNBUSDT | 5,490 | 2021-12-21 00:00 | 2026-12-24 16:00 | 8h | 0 | -0.00234347 | 0.00097286 |
| SOLUSDT (dropped) | 1,410 | 2025-09-10 00:00 | 2026-12-23 16:00 | 8h | 0 | -0.005 | 0.0001 |

- Files match `funding-backfill-manifest.json` (generated 2026-12-24T17:55Z; lists BTC/ETH/BNB 5,490 rows from
  2021-12-21, `pass: true`, SHA-256 recorded; intentionally omits SOL).
- `refresh_funding_summary.json` (mtime 2026-12-24 05:06) is **stale/wrong**: it reports 1,410 rows starting
  2025-09-10 for all 4 symbols (60-day refresh view). Only SOL actually has that short history.
- Therefore the prior E2E claim "funding only starts 2025-09-10" (`SMC-E2E/docs/E2E_V1_SPEC.md:35`,
  `SMC-E2E/ml/windows_e2e.py:5`) is **stale for BTC/ETH/BNB**; full-history funding back to 2021-12-21 is on disk.
  (Not cross-checked against a live Bybit funding endpoint; file-level internal consistency + backfill manifest only.)
- `crypto/funding_rate/` (non-`_bybit`) is a different dataset: 4,200 rows 2023-01-01..2026-10-31 for the 4 symbols
  (Binance-style source) plus `*_okx_funding.parquet`; do not mix it with `funding_rate_bybit`.

## 4. Instrument specs & fees (verified against Bybit public REST on 2026-12-26)

`GET https://api.bybit.com/v5/market/instruments-info?category=linear&symbol=<SYM>` (read-only curl):

| Symbol | contractType / settle | tickSize | qtyStep / minOrderQty | maxOrderQty | minNotionalValue | maxLeverage | fundingInterval | launchTime (UTC) |
|---|---|---:|---|---:|---:|---:|---:|---|
| BTCUSDT | LinearPerpetual / USDT | 0.10 | 0.001 / 0.001 | 1500 | 5 USDT | 150× | 480 min (8h) | 2020-03-14 20:00 |
| ETHUSDT | LinearPerpetual / USDT | 0.01 | 0.01 / 0.01 | 10000 | 5 USDT | 150× | 480 min (8h) | 2021-03-15 00:00 |
| BNBUSDT | LinearPerpetual / USDT | 0.01 | 0.01 / 0.01 | 940 | 5 USDT | 75× | 480 min (8h) | 2021-06-29 06:38 |

`contractSize` is null (linear USDT perp, base-coin quantity, multiplier 1). Matches local
`SMC_v5_for_BYBIT/bybit_lab/smc/specs.py:31-53` (and E2E copy without SOL). No local Bybit specs JSON was found in
`SMC-E2E/live/`; `SMC_v4/v5/configs/okx_instrument_specs.json` is OKX-only and **not applicable**.

Fees: **maker 2.0 bps / taker 5.5 bps per side**. Evidence: `SMC_v5_for_BYBIT/README.md:22`,
`bybit_lab/smc/specs.py:56-57`, and Nautilus `BybitFeeRate(... makerFeeRate="0.0002", takerFeeRate="0.00055")`
in `SMC_v5_for_BYBIT/live/bybit_smc_v5_live.py:1922-1925`. Independent check on
`SMC_v4/data/live_trades/BYBIT-DEMO-001_trades.csv` (17 round-trips, 2026-12-17..12-20): total `fee` /
`notional_open_usdt` = 4.02–4.04 bps (maker+maker = 2.0+2.0), 7.44–7.58 bps (maker+taker = 2.0+5.5), one 11.0 bps
(taker+taker = 5.5+5.5). `fundingFee` is 0.0 in this file (rounds short enough / no settlements captured).

## 5. Naming conventions

| Context | Convention | Evidence |
|---|---|---|
| Bybit REST / lake / CLI | plain symbol `BTCUSDT`, `ETHUSDT`, `BNBUSDT` (SOLUSDT dropped) | lake dirs `<SYM>/<tf>/<SYM>_<tf>.parquet`; `ingest_bybit_ohlcv.py:78`; `specs.py:23` (v5) |
| NautilusTrader Bybit instrument id | `BTCUSDT-LINEAR.BYBIT` (`{SYM}-LINEAR` + venue `BYBIT`) | `SMC_v5_for_BYBIT/live/bybit_smc_v5_live.py:247-252`, venue `"BYBIT"` at :320, routing :1817 |
| Bybit demo trade CSV `instId` | `BTCUSDT-LINEAR`, `ETHUSDT-LINEAR`, `BNBUSDT-LINEAR`, `SOLUSDT-LINEAR` | `SMC_v4/data/live_trades/BYBIT-DEMO-001_trades.csv` |
| E2E internal frames / orders | plain `BTCUSDT` etc. (Nautilus mapping only at live boundary) | `smc_e2e/data/parquet_source.py` `DEFAULT_SYMBOLS`, `envs/live/bybit_adapter.py` |
| Legacy OKX (to remove) | `BTC-USDT-SWAP` / `BTC-USDT-SWAP.OKX` | `SMC_v4/backtest/smc_core.py:18`, `SMC_v4/strategy/smc_live_trader_logparams.py:1171-1186` |

User wording `BTCUSDT.LINEAR` is **not used anywhere** in the three inspected repos (`grep` found no occurrence);
it is neither Bybit's raw symbol nor NautilusTrader's instrument id. Standardize on `BTCUSDT` internally and
`BTCUSDT-LINEAR.BYBIT` for NautilusTrader.

## 6. Recommended data contract / config for the E2E build

- **Universe (3):** `BTCUSDT`, `ETHUSDT`, `BNBUSDT` → Nautilus ids `BTCUSDT-LINEAR.BYBIT`,
  `ETHUSDT-LINEAR.BYBIT`, `BNBUSDT-LINEAR.BYBIT`; drop `SOLUSDT` everywhere (`SYMBOLS`, simulator loops,
  live config, UI). Venue `BYBIT`; leverage 3×; risk 1% free equity.
- **Lake roots (Linux):** `BYBIT_DATA_ROOT=/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/bybit_perpetuals`;
  `BYBIT_FUNDING_ROOT=/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/funding_rate_bybit`
  (funding layout `<SYM>/<SYM>_funding_rate.parquet`). Do **not** rely on the existing defaults: v5 specs default to
  nonexistent `/home/da/桌面/iflow/database/.../bybit_perpetuals` (`specs.py:10-21`) and E2E specs default to
  nonexistent `/home/da/桌面/database/.../crypto/futures_um` (`SMC-E2E/.../specs.py:14-19`), which on this host is a
  **Binance UM** lake (`futures_um/BTCUSDT/15m/...`, prices 16,537 at 2023-01-01, 2023-01-01..2026-12-21), not Bybit.
- **Primary timeframe:** 15m; context 1h + 4h attached strictly as-of backward on `close_ms`
  (`bybit_lab/smc/data.py:164 load_higher_tf` pattern).
- **Timestamp semantics:** `timestamp` = bar open (UTC ms); `close_ms = timestamp + tf_ms`; features/decisions use
  the bar only at `close_ms`; entry limit from bar `t` decision can only fill on bars `t+1..t+t+3` (`max_pending_bars=3`);
  no partial/forming bar in research/labels; warmup reads only `close_ms < window_start`.
- **PIT alignment:** at signal time `t = close_ms[i]`, use bars with `close_ms <= t`; funding as-of backward:
  last `ts_event <= close_ms`; label outcome requirement `outcome_close_ms <= cutoff - purge_ms`; funding completeness
  per holding interval (`ml/labels.py` marks incomplete coverage; E2E marks `INVALID_COSTS`).
- **Splits / leakage control:** rolling IS/OOS by calendar month halves (`rolling.generate_monthly_blocks`) or
  2-month blocks (`generate_blocks`); **purge/embargo 4 bars** (`4 * 900_000 ms = 3.6e6 ms`) on every IS/OOS
  boundary and label maturity horizon (e.g. H=48 bars/12h if using fixed-horizon labels); `purge_mask` enforces
  `test_start - train_end >= purge_bars*bar_ms`; never select on OOS; min trade count per window (E2E gate uses ≥20–30).
- **Funding:** include 8h funding cost for settlements while a position is open; backfill now supports full history
  for BTC/ETH/BNB from 2021-12-21 (so no need to restrict to 2025-09-10; however SOL's 2025-09-10 start is moot once
  dropped). Keep fail-closed when coverage is incomplete.
- **Cost model:** maker 2.0 bps + taker 5.5 bps per side (entry limit = maker; TP1/TP2 limit = maker; SL/market
  exits = taker); run slippage sensitivity 0 / 2 / 5 bps on taker legs (matches SMC_v5 convention). Note v5 live
  executes TP2 as MARKET (5.5 bps) while v5 simulator default `tp2_fill_mode="limit"` (2.0 bps) — align the
  simulator to the chosen live policy or keep both as an explicit ablation.
- **Strategy geometry to freeze:** decide explicitly between (a) **SMC_v4 frozen contract**
  `v4.1.0-dirichlet-pretrained-0.30`: `u_max=c_max=0.30`, `max_belief_min=0.50`, `min_score` BTC/ETH/BNB=60,
  TP1 1.5R close 50% + stop→breakeven, TP2 2.0R remainder, SL max(1.5×ATR14, 0.5%), limit offset 0.20×ATR,
  3-loss/48-bar cooldown, max 4 concurrent (`SMC_v4/configs/frozen_params.json`, `strategy/frozen_params.py`), and
  (b) **SMC_v4 log-run/backtest geometry**: same except `u_max=0.35`, `c_max=0.40`
  (`SMC_v4/configs/params_log_run.yaml:24-25`, `backtest/smc_backtest.py:504-505`, `backtest/smc_core.py:121`), or
  (c) **SMC_v5 geometry**: TP1 30% limit / TP2 70% / TP1-fallback, no breakeven, `u/c=0.30/0.30`, max 4 concurrent
  (`SMC_v5_for_BYBIT/bybit_lab/smc/params.py:27-49`; note brief's "max concurrent 3" is wrong for v5 lab params —
  max_concurrent=4 there; 3 appears only in `SMC-E2E/configs/strategy.yaml:30`). Recommendation: "transform
  SMC_v4" should preserve the v4 scoring/evidential/risk contract and v4.1 frozen geometry (a) as default, with
  exit-policy/versioned overrides; make the chosen values a single versioned frozen config.
- **Pin a data snapshot:** record SHA-256 + row count + min/max ts for the 12 OHLCV files and 3 funding files used
  by any run, because manifest/audit lag disk (section 2).

## 7. SMC_v4 code inventory & OKX coupling

`SMC_v4` HEAD `3dd901a` (2026-12-22). Contents: `backtest/` (8 scripts), `strategy/` (v4 live + archived v2),
`configs/`, `data/`, `docs/`, `research/`, `reports/`, `v5/` (OKX v5 deployment artifact), `deploy/`,
`dashboard/`, `requirements.txt`.

| Area | What exists | OKX/polars/path coupling to replace |
|---|---|---|
| `backtest/smc_core.py` (197 L) | Causal `SMCFeatures` (EMA20/50/96, ATR14/50 recursive, vol SMA20, CLV, pullback; 30/25/15/15/15 score) + `EvidentialFilter` (`u=3/S`, `C=2min/(sum)`, gate `u<=u_max`, `C<c_max`, max belief≥0.50) | `import polars as pl` (:12) → **fails on conda python** (verified `ModuleNotFoundError: No module named 'polars'`); `GOV=.../crypto/futures_swap`, `RAW=.../cryptohftdata/okx_futures` (:15-16); `SYMBOLS` 4 OKX names incl SOL (:18); `load_bars` reads `{SYM}_15m_consolidated.parquet` via `pl.read_parquet` (:143); `partial_bar` scans OKX raw trades via `pl.scan_parquet` (:166); `warmup_bars` replicates OKX REST candles (:188); `EvidentialFilter` defaults 0.35/0.40 (:121) |
| `backtest/smc_backtest.py` (664 L) | NautilusTrader repro of 2026-10-02→10-15 log; scenarios base/tp1_full/tp1_partial/no_cooldown; portfolio `Coordinator`; writes CSVs under `DATABASE_ROOT/05_backtests/...` | `import polars` (:25); imports `nautilus_trader` (MISSING in conda); `Venue("OKX")` / `*.OKX` (:469,499,528,567); `MATRIX` 4 OKX symbols (:55-60); `u_max=0.35,c_max=0.40` hardcoded (:504-505); OKX demo fees maker 0.0002 / taker 0.0005 (:485-486) — taker differs from Bybit 5.5 bps; `DATABASE_ROOT` default `W:/database` (:43-44) |
| `backtest/warmup_check.py` (61 L) | Log-target parity check for 8 warmup snapshots | targets are OKX names (:11-18); depends on `smc_core` polars/OKX raw |
| `configs/frozen_params.json`, `strategy/frozen_params.py` (126 L) | v4.1.0 frozen contract: `u_max=c_max=0.30`, TP1 50% + BE, min_score 60/60/58/60, `ct_val` {0.01,0.1,1.0,0.01}, price precision {1,2,2,1}, max 4 concurrent, 3-loss/48 bars, risk 1%, pending 3 bars | OKX symbols + contract sizing keys (`ct_val`, `price_precision`) in maps; `validate()` asserts SOL/OKX keys (:95-119). **Discrepancy:** `README.md:36` says v4.1 old `0.35/0.40` while this file at version `v4.1.0-...0.30` says 0.30/0.30; `params_log_run.yaml` and backtests use 0.35/0.40 |
| `configs/params_log_run.yaml` (60 L) | Retained 2026-10-02 log-run config | `venue: OKX`, `u_max 0.35/c_max 0.40`, OKX `min_score`/`universe`/`ct_val` |
| `strategy/smc_live_trader_logparams.py` (1215 L) | v4 live strategy (Nautilus, OKX Demo/Live); 4 symbols; TP1 50%+BE; u/c 0.30 | `from nautilus_trader.adapters.okx import ...` (:34-42); `OKXDataClientFactory`/`OKXExecutionClientFactory` (:1152-1165); REST warmup `https://www.okx.com/api/v5/market/candles` (:698); `account_id=OKX-DEMO-001` (:161,1163); `portfolio_matrix` 4 OKX symbols (:1171-1176); `instrument_id=f"{symbol}.{OKX}"` (:1185); integer `Quantity.from_int(int(contracts))` and `max(1, ...)` sizing (OKX contract count, ignores Bybit qtyStep/minNotional) |
| `v5/` (OKX v5 artifact) | `strategy/smc_live_trader_logparams.py` (1864 L) target-price exits TP1 30% limit / TP2 70% / TP1 fallback, no BE; `strategy/frozen_params.py` v5.0.0 (`u/c 0.30/0.30`, :10-45); `configs/okx_instrument_specs.json`; dashboard/deploy | OKX-only (venue, instruments, ctVal sizing, snapshot server); not Bybit |
| `data/ingest_okx_trades_15m.py` (345 L) | CryptoHFTData OKX trades → 15m consolidated lake + OKX parity | `import polars` (:28), OKX 4 symbols (:38,44), `DATABASE_ROOT` default `W:/database` (:33), exact OKX REST verify (:268-321) |
| `research/` (many scripts) | qlib/RD-Agent notes; factor mining; negative 55/55 gate results; `RDAGENT_STATUS.md`, `FACTOR_RESEARCH_REPORT.md`, `LESSONS_TP_FITTING.md` | `polars` in `build_factors.py`, `build_qlib_crypto.py`, `factor_mining.py`, `long_backtest.py`; `W:/database` defaults in all; data assumptions Binance/OKX, not Bybit |
| `deploy/`, `dashboard/` | OKX snapshot API + fixtures + standalone self-tests (`test_analytics.py`, `test_pnl_attribution.py`) | OKX API credentials/endpoints/fixtures; not Bybit |
| `requirements.txt` | `nautilus_trader==1.219.0` (comment: live 1.221.x), `pandas>=2.2`, `polars>=1.0`, ... | conda env lacks both `polars` and `nautilus_trader` |
| Tests | **No pytest suite** for strategy/backtest; only 2 OKX-fixture self-test scripts in `deploy/` | none to preserve for Bybit |

Conclusion: `SMC_v4` cannot run as-is in the target conda env (polars + nautilus missing, OKX data root/W:/ paths
absent, `crypto/futures_swap` has no parquet files on this host). Its **strategy logic** (feature/score/evidential
formula and risk rules) is compact and portable; its backtest is OKX/Nautilus-specific and should be replaced.

## 8. Reuse map (copy / adapt / rewrite)

From `SMC_v5_for_BYBIT/bybit_lab/smc` (pure pandas/numpy where noted; no polars anywhere):

| Piece | Verdict | Notes |
|---|---|---|
| `specs.py` | **Adapt** | Verified Bybit specs + fees + `floor_to_step`; change default `BYBIT_DATA_ROOT` to Linux lake, drop SOL from `SYMBOLS`, keep 3 symbols; cached/artifact roots per project. |
| `data.py` | **Copy/adapt** | `load_bars`/`validate_bars`/`compute_raw_features`/`load_higher_tf`; pandas-only, causal recursive EMA/ATR, `ready` at 55 bars, `u/C/b_bull/b_bear`; 15m-only (`close_ms=ts+900_000`). Verified with `BYBIT_DATA_ROOT` override: BTC/ETH/BNB 15m load 175,493 rows, close 2026-12-23 20:45, 24 feature cols, `ready` 175,438; 30m/1h/4h load. Caveat: `load_features` writes cache under `BYBIT_LAB_SHARED/.cache` (configure writable dir). |
| `params.py` | **Adapt** | Good versioned `StrategyParams` + grid (`u_max/c_max/min_score` retrainable, geometry frozen) but defaults are v5: `tp1_fraction=0.30`, `exit_policy="A"` (v5 fallback), `max_concurrent_positions=4`, `min_score` includes SOL 58. Add v4 geometry/exit policy + 3-symbol min_score. |
| `simulator.py` (585 L) | **Adapt** | Causal bar-level simulator: limit entry t+1..t+3, maker/taker fees, slippage, conservative/nautilus intrabar, batch/independent portfolio, cooldown, MFE/MAE, equity curve. **Gaps:** supports exit policies A/B/C/D only — no v4 "TP1 50% + breakeven" policy; no funding cost; iterates `specs.SYMBOLS` (fix to 3). |
| `purge.py` (155 L) | **Copy** | `eligible_indices`, `purge_mask`, `boundary_trim_trades`; pure numpy, label-maturity + purge/embargo; reuse directly. |
| `rolling.py` (258 L) | **Copy/adapt** | `generate_blocks` (2-month pair) and `generate_monthly_blocks` (strict causal monthly H1/H2), `evaluate_block`, `select_config` (`net_lcb`/`win_rate`/`net_pnl`), `summarize_blocks`; reuse for walk-forward. |
| `metrics.py` (98 L) | **Copy** | Wilson lower bound, round metrics (fees, PF, DD, right-tail, R), `gate_verdict` (IS/OOS both > threshold). |
| `causality.py` (291 L) | **Copy/adapt** | Feature future-mutilation, incremental parity, label maturity probe/selftest, trade causality/purge-boundary checks, artifact metric recompute. Strong anti-hallucination asset; adapt default symbol/data root. |
| `incremental.py` (108 L) | **Copy** | Online feature state mirrored to SMC_v4 `smc_core`; used for live/parity. |
| `nautilus_engine.py` (596 L) | **Adapt** | Nautilus parity engine (venue BYBIT, bar-close exits, internal ledger); requires `nautilus_trader` (absent here). |
| `live/smc_core.py` (254 L), `live/bybit_smc_v5_live.py` (2258 L) | **Adapt** | Bybit live sizing (USDT risk budget → base qty aligned to qtyStep/minQty/minNotional, uses `BybitFeeRate` 2.0/5.5 bps), instrument id `{SYM}-LINEAR.BYBIT`, Bybit Demo REST/WS, TP2 market; replace v5 geometry with chosen v4 contract and 3 symbols. |
| `bybit_lab/tests/test_foundation.py`, `test_purge.py` | **Adapt** | Pytest-style tests for causality/incremental/rolling/simulator-Nautilus parity and purge; NOT executed in Phase 1 (read-only). |

From `SMC-E2E/SMC-E2E` (`smc_e2e/` + `ml/`, `e2e-v1`, 34 test files)

| Piece | Verdict | Notes |
|---|---|---|
| `smc_e2e/core` (clock/events/interfaces/strategy/types/config) | **Copy/adapt** | Frozen config hashing, event/order/fill types, strategy accounting; 3-symbol default `BTCUSDT/ETHUSDT/BNBUSDT`. |
| `smc_e2e/data` (`PITTable`, `BybitLakeDataSource`, `parquet_source`, `incremental`, `manifest`, `quality`) | **Copy/fix** | PIT bitemporal `as_of`, close_ms normalization, funding candidates. **Fix roots:** defaults resolve to `/home/da/桌面/database/.../futures_um` (missing/Binance) and funding default root = data_root; point to Bybit lake + `funding_rate_bybit`. Expected parquet layout `<root>/<SYM>/<freq>/<SYM>_<freq>.parquet` matches Bybit lake. |
| `smc_e2e/evaluation` (`splits`, `metrics`, `report`, `tca`) | **Copy** | PurgedKFold, CombinatorialPurgedCV, walk-forward with embargo, metrics/TCA/reporting. |
| `smc_e2e/risk`, `portfolio`, `execution` | **Copy/adapt** | Risk engine/limits/drawdown/circuit breaker/kill switch, position sizing/constructor, router/state machine/reconciliation; useful E2E execution layer. |
| `smc_e2e/envs` (backtest adapter, paper shadow, live guard) | **Copy/adapt** | `smc_adapter` wraps `bybit_lab.smc.simulator`; live adapter is a fail-closed guard seam (demo env flags), not order placement. |
| `smc_e2e/features`, `signals/smc_v5.py`, `ops/cli`, `observability`, `research` (registry/ledger) | **Copy/adapt** | Useful E2E scaffolding; `signals/smc_v5.py` calls `live.smc_core` and `bybit_lab.smc.params` — repoint to v4 geometry. |
| `ml/` (17 modules, 8 tests) | **Copy/adapt** | Full research/training stack: causal 41-feature panel (SMC + raw + funding + 1h/4h + cross-section), triple-barrier labels with funding + completeness, torch models MLP/TCN/Transformer, deterministic fold training, gates, validation-only scaling, immutable registry, demo-only inference, SQLite ledger. Existing `ml/README.md` uses `W:/database` paths and `E2E_SPEC` funding-start note is stale; fix before use. |
| `configs/strategy.yaml` | **Fix** | `min_score` values are `0.6` (:23-26) while SMC scores are 0–100 and gate compares `score >= min_score` → with 0.6 every nonzero score passes. Should be 60.0 (BTC/ETH/BNB). `max_concurrent: 3` vs v4 frozen 4 — choose explicitly. |
| `bybit_lab/smc/specs.py` (E2E copy) | **Fix** | Already 3 symbols, but default root is `/home/da/桌面/database/.../crypto/futures_um` and comment says old `bybit_perpetuals` no longer exists — false on this host; point to bybit_perpetuals. |

## 9. Migration plan (Phase 2 proposal)

1. **Freeze config + data snapshot:** create project config with 3 symbols, `BYBIT_DATA_ROOT`/`BYBIT_FUNDING_ROOT`
   absolute Linux paths, timestamp/close semantics, fee/slippage model, chosen v4 frozen geometry; compute SHA-256 +
   row counts for the 12 OHLCV + 3 funding files; decide whether to refresh stale 30m/1h/4h and manifest/audit first.
2. **Port core to pandas:** replace `SMC_v4/backtest/smc_core.py` with the `bybit_lab/smc/data.py` +
   `incremental.py` implementation (v4 feature/score/evidential formula), validated against v4 `SMCFeatures` outputs
   on shared bars and the existing `warmup_check.py`/`signal_parity.py` targets (after mapping OKX windows/data).
3. **Build E2E package skeleton:** adopt `smc_e2e/` layout (`core/data/features/signals/portfolio/risk/execution/
   envs/evaluation/research/observability/ops`) + `ml/` research loop; copy PIT/data/splits/risk/registry; fix all
   path defaults and the 3-symbol universe; add v4 exit policy (IF-1b TP1 50% + breakeven) to the simulator alongside
   v5 policies; add funding cost to simulator/labels with completeness checks.
4. **Backtest parity:** adapt `simulator.py` + optional `nautilus_engine.py` to venue `BYBIT` and
   `{SYM}-LINEAR.BYBIT`, Bybit specs/sizing, maker 2.0 / taker 5.5 bps (+ slippage sweep), 3 symbols; run
   causality/incremental/purge/parity tests (SMC_v5 test_foundation + test_purge templates) and E2E data tests.
5. **Walk-forward & training:** monthly/2-month rolling IS/OOS with 4-bar purge/embargo, label maturity check,
   gates (`net_lcb`, min trades), then wire the `ml/` model/scaling/registry/inference pipeline on the funded panel.
6. **Execution/live seam:** adapt `live/bybit_smc_v5_live.py` + `live/smc_core.py` for 3 symbols, v4 geometry,
   Bybit Demo default, fail-closed live guard; replace OKX dashboard/snapshot (`deploy/snapshot_server.py`,
   `deploy/check_okx.py`, fixtures) with Bybit equivalents from `SMC_v5_for_BYBIT`/`SMC-E2E`.
7. **Tests/CLI/docs:** add pytest coverage for strategy/backtest/CLI (SMC_v4 currently has none), document data
   contract and versioned frozen params; keep every experiment artifact + recompute audit.

## 10. Risks / caveats (evidence-backed)

1. **Data not current to 2026-12-26:** 15m ends 2026-12-23 20:30 (last close 20:45), 30m ends 2026-12-21 18:30,
   1h/4h end 2026-12-22; funding ends 2026-12-24 16:00. Refresh before any live/forward test.
2. **Governance artifacts stale:** `manifest.json`, `audit_report_bybit_linear_ohlcv.json`, `defects.json` reflect
   2026-12-21 (rows/ends/175,295 etc.) while parquet files were appended on 2026-12-22/24 by
   `refresh_bybit_data.py` (which bypasses raw/meta/manifest/audit). Never trust manifest counts; re-audit on load.
3. **Raw lake is stale and contains one partial bar** (15m 2026-12-21 19:15 differs from finalized governed row;
   30m has 1 raw-only incomplete bar). Do not rebuild governed from raw without the completed-bars rule.
4. **Funding summary stale:** `refresh_funding_summary.json` says 1,410 rows/2025-09-10 for all 4 symbols; actual
   BTC/ETH/BNB are 5,490 rows/2021-12-21 (matches `funding-backfill-manifest.json`). Only SOL is short.
5. **v4 geometry ambiguity:** `configs/params_log_run.yaml` + `smc_backtest.py` + `smc_core.py` default use
   `u_max/c_max = 0.35/0.40`, while `frozen_params.py/json` (`v4.1.0-...0.30`) and live strategy use 0.30/0.30.
   Brief's "u_max/c_max 0.35/0.40" matches the log-run/backtest config, not the frozen v4.1 contract — pick and
   version it explicitly.
6. **v5 contract differences:** v5 lab defaults TP1 30% / TP2 70% / TP1 fallback, no breakeven, u/c 0.30/0.30,
   **max concurrent 4** (`params.py:29`), 4 symbols incl SOL; TP2 market in live (taker 5.5 bps) vs limit in
   simulator default (maker 2.0 bps). SMC-E2E `configs/strategy.yaml` uses max_concurrent 3 and `min_score 0.6`
   (unit-scale bug: should be 60).
7. **Broken default paths:** SMC_v5 `bybit_lab/smc/specs.py` → `/home/da/桌面/iflow/database/.../bybit_perpetuals`
   (missing); SMC-E2E copy → `/home/da/桌面/database/.../futures_um` (missing, and `futures_um` on disk is Binance UM,
   not Bybit). Always set `BYBIT_DATA_ROOT`/`BYBIT_FUNDING_ROOT` explicitly.
8. **Runtime gaps:** conda env has no `polars` and no `nautilus_trader`; SMC_v4 `smc_core.py` import fails on polars
   (verified); Nautilus backtests/live need a separate env (`requirements.txt` pins 1.219 for repro / 1.221 live).
   `pytest 9.2.0` **is** present (contrary to the shared brief).
9. **Naming:** use plain `BTCUSDT` internally + `BTCUSDT-LINEAR.BYBIT` for NautilusTrader; `BTCUSDT.LINEAR` is not
   accepted/used anywhere.
10. **Funding absent in SMC_v5 simulator branches** (`rework_exits/run_exits.py:418` says funding data ABSENT,
    excluded); E2E `ml/labels.py` adds funding cost and completeness but must be wired into the final chosen path.
11. **No full tests/backtests run here** (Phase 1 read-only); verified: parquet/funding audit scripts, raw↔governed
    comparison, manifest/audit reads, Bybit REST instruments-info, fee reconciliation on demo CSV, conda env imports,
    `bybit_lab.smc.data.load_bars/compute_raw_features` on all 3 symbols with `BYBIT_DATA_ROOT` override.
