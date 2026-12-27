# 01 — RD-Agent Tutorial Ch.4 Study + SMC_v4 → Bybit E2E Architecture Design

- Agent: `arch-tutorial` (Phase 1, read-only on repos/lake)
- Date: 2026-12-26 UTC
- Inputs read: tutorial pages (ch.2–4) via `https://chcc.blog/rdagent/...`; installed `rdagent 1.0.0` in `/home/da/miniconda3/envs/rdagent`; `SMC_v4` @ `3dd901a`; reference `SMC_v5_for_BYBIT`, `SMC-E2E` (`e2e-v1`), Bybit lake under `/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/`.
- Deliverable scope: architecture proposal only; no repo edits, no training/backtest runs. Read-only smoke: `SMC-E2E/smc_e2e` import + 3 test files ran on conda python (no cache/bytecode written); repos left clean (SMC-E2E `requirements.txt` was already modified before this task, untouched by me).

---

## 0. Key verdicts (TL;DR)

1. The tutorial's "end-to-end" is a **manual 10-stage loop** (data → cleaning → factor engineering → factor screening → model training → signal → portfolio → risk → execution → attribution → optimization) with RD-Agent used only as an LLM-hosted factor/model miner; its CLI examples (`rdagent fin_factor --config ...`) are **not real** for RD-Agent 1.0.0 — the real CLI has no `--config` option; config is env-var + YAML templates (`rdagent/app/cli.py:82-112`, `rdagent/app/qlib_rd_loop/conf.py:8-176`).
2. The tutorial's example config keys (`factor_mining.*`, `population_size`, `factor_universe`, `n_iters`-style knobs) do not exist in installed RD-Agent 1.0.0; its sample backtest numbers are labelled "预期回测结果示例" (expected), not measured; its data cleaner uses `bfill()` (future leak) and a stock `csi_800`/yfinance universe.
3. `SMC_v4` is an OKX 4-symbol 15m SMC system pinned to `nautilus_trader==1.219.0` + `polars>=1.0` (`SMC_v4/requirements.txt:1-7`). On this host `/home/da/miniconda3/envs/rdagent` (Python 3.10.22) has pandas/numpy/pyarrow/lightgbm/sklearn/torch-cpu/**pytest 9.2.0** (brief's "no pytest" is wrong) but **no polars, no nautilus_trader, no qlib**; `rdagent4qlib` env has qlib but no rdagent. So the new E2E path must be **pure pandas/numpy (+ optional lightgbm/torch)** with a pure-python backtester.
4. Bybit lake is ready for the new universe: BTC/ETH/BNB **15m 175,493 bars each, 2021-12-21 19:30 → 2026-12-23 20:30 UTC, exact 15m grid, 0 gaps/dups**; 30m/1h/4h present; funding **5,490 rows per symbol, 2021-12-21 00:00 → 2026-12-24 16:00 UTC, 8h grid, 0 gaps** (docs claiming funding starts 2025-09-10 are stale: `refresh_funding_summary.json` vs `funding-backfill-manifest.json`).
5. Blueprint: add `SMC_v4/e2e/` (pure-pandas deterministic pipeline: data → causal features/factors → triple-barrier net-R labels → walk-forward train → deterministic backtest → gates → immutable registry → paper/demo Bybit adapter), keeping `e2e` free of OKX, polars, nautilus, and LLM calls; reuse/adapt `SMC_v5_for_BYBIT/bybit_lab/smc/*` (pandas) and `SMC-E2E/smc_e2e`/`ml` contracts by copying into `SMC_v4/e2e/` rather than importing sibling repos.
6. Several source-of-truth conflicts must be resolved before coding: `u_max/c_max` is **0.30/0.30** in `strategy/frozen_params.py` & `configs/frozen_params.json` but **0.35/0.40** in `configs/params_log_run.yaml`, `backtest/smc_core.py`, `backtest/smc_backtest.py`, and the task brief; max concurrent is 4 in v4 files vs 3 requested; `SMC_v5_for_BYBIT` README says 3 symbols but `bybit_lab/smc/specs.py` still includes SOL.

---

## 1. RD-Agent tutorial chapter 4 study

### 1.1 What the tutorial means by E2E

From `https://chcc.blog/rdagent/tutorial_chapter4_quantitative_investment/` (§策略框架设计) the architecture is a manual loop:

`市场数据 → 数据清洗 → 因子工程 → 因子筛选 → 模型训练 → 信号生成 → 组合构建 → 风险控制 → 执行交易 → 绩效归因 → 策略优化 → 模型训练`

| Stage (tutorial) | Concrete content in the tutorial | Concept worth borrowing for SMC_v4 E2E | Caveat |
|---|---|---|---|
| Data management | `MarketDataManager`, yfinance/tushare/akshare, `csi_800`, outlier z-score on returns, `ffill/bfill` | Explicit data contract + cleaning + manifests | `bfill` leaks future; stock data model not perp/funding |
| Factor engineering | `MomentumFactors`: ROC 5/10/20/60/120, weighted momentum, risk-adjusted momentum, relative momentum | Versioned factor catalog with category metadata | Uses `np.sqrt(252)` equity annualization; no crypto/perp costs |
| Factor screening/validation | `FactorValidator`, IC/RankIC/IC_IR/turnover/coverage; multi-objective weights `ic 0.4 / ic_ir 0.3 / turnover -0.2 / coverage 0.1`; `shift(-1)` return label | Multi-metric factor screening + turnover/cost awareness; **IS-only selection** | No purge/embargo, no OOS isolation in snippet |
| Factor mining (RD-Agent) | `factor_mining_config.yaml` with `max_iterations`, `population_size`, `factor_universe`, `llm.*`; `rdagent fin_factor --config ...` | Read-only offline hypothesis generator (agent reviews; not in loop) | Config schema/CLI flag **do not exist** in rdagent 1.0.0 |
| Model evolution | `model_evolution_config.yaml` (`linear/tree/neural/ensemble`, `bayesian`, `n_trials`, `time_series_split`); `rdagent fin_model --config ...` | Model-family comparison + time-series splits | Same nonexistent CLI/config |
| Portfolio optimization | `cvxpy` max `expected return − risk penalty`, turnover constraint, sector limits, `max_turnover` | Explicit risk-budget/portfolio constraint code | Sector limits meaningless for 3 crypto perps; must be frozen SMC sizing instead |
| Risk management | `MarketRiskMonitor` (beta, VaR), `FactorRiskMonitor`, `ConcentrationRiskMonitor`, `LiquidityRiskMonitor`, composite risk score | Independent risk layer + kill-switch/drawdown/limits | Illustrative code, no exchange-level reconciliation |
| Backtest & attribution | `BacktestFramework`, Sharpe/maxDD, `PerformanceAttribution`, `PerformanceVisualizer`; output **"预期回测结果示例"** (`total_return 0.267`, `sharpe_ratio 1.75`, etc.) | Report layout: metrics + attribution + plots | Numbers are illustrative, not measured; no funding/fees/slippage model |
| End-to-end runner | `main.py` calls data → factors → validator → `os.system("rdagent fin_factor --config ...")` → `rdagent fin_model --config ...` → `QuantitativeStrategy.run_backtest('2022-01-01','2024-12-31')` | One deterministic driver command with stage outputs | Shells out to LLM agents; not deterministic |

Practical-cases page (`https://chcc.blog/rdagent/tutorial_chapter4_practical_cases/`) adds `rdagent fin_quant --config quant_strategy_config.yaml --universe csi_800 --start-date 2020-01-01 --end-date 2024-12-31 --rebalance-freq monthly`.

### 1.2 Tutorial claims verified vs schematic

| # | Tutorial claim (source) | Status | Evidence |
|---|---|---|---|
| 1 | `rdagent fin_factor --config factor_mining_config.yaml` (ch.4 quant §🤖1-2; ch.3 "启动命令") | **WRONG/schematic** | Installed 1.0.0: `rdagent fin_factor --help` shows only `--path`, `--step-n`, `--loop-n`, `--all-duration`, `--checkout/--no-checkout`; `rdagent/app/cli.py:82-91` |
| 2 | `rdagent fin_model --config model_evolution_config.yaml` (ch.4 quant §📈1-2) | **WRONG/schematic** | `rdagent fin_model --help` same 5 options; `rdagent/app/cli.py:93-101` |
| 3 | `rdagent fin_quant --config ... --universe csi_800 --start-date ... --rebalance-freq monthly` (practical cases) | **WRONG/schematic** | `rdagent/app/cli.py:104-112` only `path/step_n/loop_n/all_duration/checkout` |
| 4 | `factor_mining_config.yaml` keys (`factor_mining.scenario`, `max_iterations`, `population_size`, `factor_universe`, `optimization`, `llm.api_key`); `model_evolution` keys (`n_trials`, `bayesian`, `time_series_split`) | **WRONG/schematic** | `grep` over installed `rdagent` package: 0 hits for `factor_mining_config`, `model_evolution_config`, `population_size`, `factor_universe`, `max_iterations`, `n_trials` (only unrelated `bayesian-optimization` in Kaggle env yaml) |
| 5 | How real RD-Agent 1.0.0 is configured | **Real** | Env vars via pydantic-settings: `QLIB_FACTOR_*`, `QLIB_MODEL_*`, `QLIB_QUANT_*` (`app/qlib_rd_loop/conf.py:8-176`); qlib experiment YAML templates in `scenarios/qlib/experiment/{factor,model}_template/conf_*.yaml` (installed copy is locally patched to `provider_uri: ~/.qlib/qlib_data/crypto_hft`, `market: crypto_hip3`, `benchmark: BTCUSDT`; `factor_runner.py.bak` exists) |
| 6 | `rdagent --help` commands list: `data_science`, `fin_factor`, `fin_model`, `fin_quant`, `general_model`, `health_check`, `ui` (ch.2) | **Real** | `rdagent --help` output matches; `app/cli.py:82-199` |
| 7 | `rdagent data_science --competition ...`, `rdagent ui --port --log-dir --debug`, `rdagent health_check --no-check-env --no-check-docker` (ch.2) | **Real** | `app/cli.py:45-62, 130-146, 185-191` |
| 8 | Data cleaning `fillna(method='ffill').fillna(method='bfill')` on price data (ch.4 quant §数据获取) | **BUG (leak)** | Backward fill uses future bars; violates causal feature/label design; tutorial also uses `yfinance` for `csi_800` A-shares (illustrative only) |
| 9 | Backtest output `total_return 0.267 / annual_return 0.156 / sharpe_ratio 1.75` (practical cases) | **Illustrative, not measured** | Page labels block `# 预期回测结果示例` ("expected backtest result example"); no artifact/command produced it |
| 10 | "pip install rdagent" then run fin_factor end-to-end (ch.4 overview/quant) | **Incomplete reality** | Real `fin_factor/fin_model/fin_quant` need a qlib binary dataset (`qlib` package + `~/.qlib/qlib_data/...`), Docker or LocalEnv, LLM + embedding credentials; in this host qlib and rdagent are split across envs (§1.3) |

Concepts worth keeping from the tutorial despite schematic code: (a) factor catalog + multi-metric screening (IC/RankIC/IC_IR/turnover/coverage), (b) model evolution as an offline comparison stage, (c) explicit portfolio constraints (risk/turnover), (d) layered risk monitors + independent kill logic, (e) attribution + report generation, (f) a single project driver. Concepts to reject: LLM agents inside the deterministic daily loop, `bfill`/no-purge validation, hardcoded "expected" metrics, single-metric win-rate optimization.

### 1.3 Installed RD-Agent 1.0.0 reality (this host)

- `pip show rdagent` → `Version: 1.0.0`, location `/home/da/miniconda3/envs/rdagent/lib/python3.10/site-packages`; console entry `rdagent = rdagent.app.cli:app` (`bin/rdagent` works; `rdagent --help` lists 12 commands).
- The installed package has **no top-level `rdagent/__init__.py`** (namespace-style dirs only; `python -m rdagent` → `No module named rdagent.__main__; 'rdagent' is a package and cannot be directly executed`), so invoke the `rdagent` console script or `rdagent.app.cli` directly.
- Package check on conda python 3.10.22: `qlib: False`, `fire/typer/pydantic_settings/litellm/openai: True`. `rdagent4qlib` env (same Python 3.10.22) has `qlib: True`, `rdagent: False`, `pytest: False`, no polars/nautilus. There is no environment here with `qlib + rdagent` together.
- Installed qlib templates were modified before this session (crypto_hft/crypto_hip3/BTCUSDT; `factor_runner.py` patched vs `.bak` at `scenarios/qlib/developer/`). Do not treat that as proof that `fin_factor/fin_model` run.

---

## 2. Target repo + reference repo structure

### 2.1 `SMC_v4/` (target, git `3dd901a`, clean)

| Area | Files / facts | E2E implication |
|---|---|---|
| Frozen strategy contract | `strategy/frozen_params.py` (`FROZEN_VERSION="v4.1.0-dirichlet-pretrained-0.30"`, ATR14/50, EMA20/50/96, VOL20, pullback 0.50, entry 0.20×ATR, SL `max(1.5×ATR14,0.5%)`, TP1 1.5R **50% + breakeven**, TP2 2.0R, `u_max=0.30`, `c_max=0.30`, `max_belief_min=0.50`, risk 1%, `max_concurrent=4`, 3-loss/48-bar cooldown, pending 3 bars; `validate()` at import) | Keep geometry frozen; new config must pin and hash it |
| Config discrepancy | `configs/params_log_run.yaml:24-25` `u_max: 0.35, c_max: 0.40`; `backtest/smc_core.py:121` defaults 0.35/0.40; `backtest/smc_backtest.py:504-505` hardcodes 0.35/0.40; `strategy/smc_live_trader_logparams.py:1196-1197` and `configs/frozen_params.json:19-20` use **0.30/0.30** | Must pick one canonical baseline (brief says 0.35/0.40, v4.1 frozen says 0.30/0.30); expose both as named `baseline_id` variants, never silent default |
| v5 in same repo | `v5/strategy/frozen_params.py` = OKX target-price exits: TP1 30% LIMIT, TP2 70% LIMIT, TP1 fallback, no breakeven (`BREAKEVEN_AFTER_TP1=False`), still 4 symbols incl. SOL | Keep v5 as legacy OKX variant; new Bybit E2E targets v4 geometry |
| Live/backtest code | `strategy/smc_live_trader_logparams.py` (Nautilus + OKX adapter imports, 1215 lines); `backtest/smc_core.py` imports pandas+**polars** (`smc_core.py:11-12`), reads OKX `futures_swap/..._consolidated.parquet` (`:15, :141-146`) and OKX raw trades for partial bars (`:149-184`); `backtest/smc_backtest.py` imports **nautilus_trader** (`:27-39`), OKX venue, 4 symbols incl. SOL (`:55-60`), starting balance 94,348.44 USDT (`:531`) | Neither runs on conda rdagent python (polars/nautilus absent). Treat as legacy archived OKX repro suite; new E2E must not import them |
| Data pipeline | `data/ingest_okx_trades_15m.py` CryptoHFTData → OKX 15m governed lake; `docs/DATA_GOVERNANCE.md` contract | Legacy only; keep untouched; new E2E reads Bybit lake directly (read-only) |
| Research artifacts | `research/factor_mining.py` (qlib Alpha158-style expressions, reads **Binance `futures_um`** `:18-23`, 4 symbols, `polars` import `:16`); `mining_summary.json` selected VMA5, IS AUC 0.5276 / OOS 0.4988, `pass_55_55=false`; `FACTOR_RESEARCH_REPORT.md:11-16` 7,376 rounds, net -191,849, 0/36 months pass; `monitor_status.json` `last20_win_rate 0.45, halt_now true`; `rdagent_run/*` 3-loop summary IC 0.0031/0.0309/0.0372 `pass_55_55=true` but `rdagent_combo_gate.json` points to `/opt/rdrun_auto5/.../combined_factors_df.parquet` (absent here → unverifiable) | Seed `e2e/factors` catalog from Alpha158-style expressions; re-evaluate on Bybit 3-symbol data; never reuse Binance/OKX numbers as Bybit evidence |
| Tests | No `tests/` directory in SMC_v4; `requirements.txt` pins `nautilus_trader==1.219.0`, `polars>=1.0` | New `e2e/tests/` must be pytest-based (pytest 9.2.0 available on conda python) |

### 2.2 Bybit data lake (verified by direct parquet inspection, read-only)

Root: `/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/bybit_perpetuals/<SYM>/<tf>/<SYM>_<tf>.parquet`
Funding root: `.../crypto/funding_rate_bybit/<SYM>/<SYM>_funding_rate.parquet`

| Symbol | TF | Rows | First (UTC) | Last (UTC) | Grid | Dups |
|---|---|---:|---|---|---|---:|
| BTC/ETH/BNB (each) | 15m | 175,493 | 2021-12-21 19:30 | 2026-12-23 20:30 | exact 15m | 0 |
| BTC/ETH/BNB (each) | 30m | 87,647 | 2021-12-21 19:30 | 2026-12-21 18:30 | exact 30m | 0 |
| BTC/ETH/BNB (each) | 1h | 43,843 | 2021-12-21 20:00 | 2026-12-22 14:00 | exact 1h | 0 |
| BTC/ETH/BNB (each) | 4h | 10,960 | 2021-12-21 20:00 | 2026-12-22 08:00 | exact 4h | 0 |
| BTC/ETH/BNB (each) | funding | 5,490 | 2021-12-21 00:00 | 2026-12-24 16:00 | exact 8h | 0 |

- OHLCV columns: `timestamp` int64 ms (bar OPEN, UTC) + `datetime` timestamp[ns] + `open/high/low/close/volume/quote_volume`. `defects.json` (BTC) reports 0 gaps for all 4 TFs; my `pd.to_datetime` diff check confirms exact spacing for all 3 symbols/TFs.
- Funding columns: `ts_event` int64 ms, `funding_interval_hours` (8), `funding_rate` (range BTC -0.000907..+0.001128; ETH -0.003305..+0.000972; BNB -0.002343..+0.000973).
- SOL files also exist in the lake (same 15m row count; funding only 1,410 rows) but must be excluded from the new E2E universe.
- Naming note: lake files are `<SYM>_<tf>.parquet` (no `_consolidated`), unlike OKX `futures_swap` (`..._consolidated.parquet`) and unlike the doc comment in SMC-E2E `bybit_lab/smc/data.py:17-33`.
- SMC_v5 `bybit_lab/README.md:6` says "175,295 15m bars ... to 2026-12-21 19:00"; actual current lake is 175,493 bars to 2026-12-23 20:30 [stale doc number].
- Legacy OKX lake still exists: `crypto/futures_swap/{BTC,ETH,SOL,BNB}-USDT-SWAP/15m/..._consolidated.parquet` (and the older `futures_um` Binance lake used by `research/factor_mining.py`). New E2E must ignore both.

### 2.3 Reference repos (reference only, do not edit/copy blindly)

- **`SMC_v5_for_BYBIT/bybit_lab/smc/`** (pandas/numpy; only `nautilus_engine.py` needs nautilus):
  - `specs.py` — Bybit instrument specs (`price_precision/increment`, `size_increment`, `min_qty`, `min_notional`, `max_qty`), maker 2.0 bps / taker 5.5 bps, `floor_to_step`; note its default `BYBIT_DATA_ROOT` is `/home/da/桌面/iflow/database/...` (does not exist here) and `SYMBOLS` still has 4 incl. SOL (`:12-25`).
  - `data.py` — `load_bars`, `validate_bars` (monotonic/dup/OHLC envelope/positive/negative volume/grid alignment), causal `compute_raw_features` (vectorized EMA/ATR recursive matching live; SMC score 30/25/15/15/15; `u/b_bull/b_bear/C`), `load_higher_tf` 1h/4h, `load_all_features`.
  - `params.py` — `StrategyParams` dataclass, frozen geometry + retrainable gate params (`u_max/c_max/min_score`) + exit-policy switches (`A` fallback, `B/C/D`, `tp2_fill_mode limit|market`, `intrabar_mode conservative|nautilus`, `portfolio_mode batch|independent`), `to_json/hash`, `grid_params`.
  - `simulator.py` — fast bar simulator `SMCBacktester(market, params).run(start_ms, end_ms, extra_gate=None, signal_fn=None, collect_signals=True)`; decisions at bar close t, orders fill only t+1..t+max_pending_bars; conservative intrabar (SL first) or nautilus (TP first); `signal_fn(symbol, i, ts_ms, bt) -> (direction, score, sl_dist, atr_sig) | None` is the ML hook; produces rounds/legs/signals/equity_curve; batch portfolio weighting by score; `max_concurrent_positions`; per-symbol 3-loss/48-bar cooldown.
  - Missing for v4: no `breakeven_after_tp1` field (v5 only sets TP1 30% + fallback, no SL move); `tp1_fraction` exists (`params.py:27`), so v4 adaptation must add breakeven-stop logic in simulator/labels and set `tp1_fraction=0.50`, `max_concurrent_positions=3`.
  - `metrics.py` — `wilson_lower`, `round_metrics` (trades/WR/Wilson LB/gross/fees/net/net_expectancy LB/PF/maxDD/right-tail/avg_r/max_consec_losses), `gate_verdict` (IS & OOS WR >60%, min 20 trades, positive net), `rolling_win_rate`.
  - `causality.py` — feature future-mutilation test, incremental parity, label maturity probe, trade causality, artifact audit, recompute metrics from CSV.
  - `purge.py` / `rolling.py` — `eligible_indices`, `purge_mask`, boundary trim; monthly blocks IS=days 1–15 / OOS=days 16–end, selection on IS (`net_lcb`), 3-block rolling summary.
- **`SMC-E2E/SMC-E2E/`** (branch `e2e-v1`):
  - `smc_e2e/core/` — stdlib-only `types.py` (Bar/Order/Fill/Position/AccountSnapshot/SignalIntent), `interfaces.py` (Clock/DataSource/FeaturePipeline/SignalGenerator/PortfolioConstructor/OrderRouter/RiskManager), `strategy.py` (`Strategy.step(asof_ms)` shared by envs), `config.py` (fail-closed unknown keys + canonical hash).
  - `smc_e2e/data/parquet_source.py` — `BybitLakeDataSource` (DEFAULT_SYMBOLS `(BTCUSDT, ETHUSDT, BNBUSDT)` at `:35`; bar path `data_root/symbol/freq/symbol_freq.parquet` `:105-107`; funding candidate paths `:109-119`); `pit.py` PITTable.
  - `smc_e2e/features/pipeline.py` — `CausalFeaturePipeline` wrapping `bybit_lab.smc.data.compute_raw_features`; `MLFeaturePipeline` lazy wrapper of `ml.features`.
  - `smc_e2e/signals/smc_v5.py` / `ml_policy.py` — SMC v5 intents + ML prediction adapter (parses `expected_net_r`, `sl_dist`, `atr_sig`, `priority`; no order placement).
  - `smc_e2e/portfolio/constructor.py` — `SMCFrozenPortfolio` (max concurrent, per-symbol risk weight `risk_pct*close/sl_dist`, aggregate risk cap 3%, leverage cap 3×).
  - `smc_e2e/risk/engine.py` + `limits/circuit_breaker/kill_switch/drawdown/rate_limit` — independent RiskEngine with pre-trade checks, audit JSONL, circuit breaker NORMAL→…→FROZEN, dual-approval kill switch.
  - `smc_e2e/execution/state_machine.py` + `router.py` + `reconciliation.py` — order lifecycle, SimulatedRouter/ShadowRouter/NoopRouter.
  - `smc_e2e/evaluation/` — `splits.py` (PurgedKFold, CombinatorialPurgedCV, walk_forward_indices), `metrics.py` (maxDD, Sharpe/Sortino/Calmar, PF, net expectancy, block bootstrap LCB, Monte Carlo, PSR/DSR/PBO), `tca.py`, `report.py`.
  - `smc_e2e/research/registry.py` (immutable sha256 manifest, atomic publish/verify/activate/rollback, 50 MiB cap), `ledger.py` (SQLite WAL runs/trials; every trial counts), `strategy_yaml.py`.
  - `smc_e2e/envs/` — bootstrap builds 6 components for research/backtest/paper/live; live adapter guarded by `SMC_E2E_ALLOW_LIVE=1` / `SMC_E2E_DEMO=1` (`envs/bootstrap.py:8-10`, `envs/live/bybit_adapter.py:31-44`); `ops/cli.py` commands `validate-config`, `risk-check`, `risk-guard`, `health`, `metrics` (`ops/cli.py:232-259`).
  - `ml/` — `windows_e2e.py`/`windows_full.py` funded/full weighted windows (W_4..W_1, VALIDATION, HOLDOUT, 4-bar purge/embargo), `features.py` 41-feature causal panel (SMC 9 + ret/rvol/range/misc/time/funding/relmom + HTF 1h/4h + cross-sectional ranks; `FEATURE_NAMES` `:46-93`), `labels.py` per-bar per-direction triple-barrier net-R with funding and TP2 market/limit (`:294-379`), `selection.py` causal threshold on validation tail, `models.py` MLP/TCN/Transformer dual-head `[B,4]`, `dataset.py` maturity/weights, `train.py` deterministic fold training, `gates.py` 9 frozen gates (OOS trades≥40, block5d EV LCB>0, PF>1.2, maxDD≤20%, Sharpe>0, all stages OOS EV>0, month clusters≥6, month LCB>0, funding valid), `evaluate.py` `signal_fn` runner, `registry.py`/`infer.py` demo-only, `ledger.py`, `scaling.py`.
  - `scripts/e2e_cycle.py` subcommands `folds|scaling|infer|status` (`:346-398`); `bybit_lab/automation/sync_bybit_ohlcv.py` for 15m sync.
- Caveats found in reference docs (do not propagate blindly):
  - `SMC-E2E/docs/E2E_ARCHITECTURE.md:19-21, 72-89` cite `stage_artifacts/summary.json` and clean-v1/VPS numbers; `stage_artifacts/` is absent in this fresh clone → [UNVERIFIED] here.
  - `E2E_ARCHITECTURE.md:25-32` says funding starts 2025-09-10 and was backfilled 2026-12-25; current funding parquet is full-history 5,490 rows from 2021-12-21 (`funding-backfill-manifest.json`), while `refresh_funding_summary.json` still records the old 1,410-row summary. Treat `funding-backfill-manifest.json`/actual parquet as authoritative.
  - `docs/REBUILD_RUNBOOK.md:24-33` & `SMC-E2E/README.md:65-70` use `/home/da/.venvs/e2e/bin/python`, which does not exist on this host; conda rdagent python can import the package and run its tests (verified: `smc_e2e` modules import OK; `test_core.py/test_signals.py/test_risk.py` → **94 passed in 4.84s** with `PYTHONDONTWRITEBYTECODE=1 -B -p no:cacheprovider`).
  - SMC-E2E `bybit_lab/smc/specs.py:17-20` default `BYBIT_DATA_ROOT` points to `/home/da/桌面/database/.../futures_um` (wrong host/path for our lake); `data.py` prefers `_consolidated.parquet` then legacy `<SYM>_<tf>.parquet` (our lake matches legacy). Always set `BYBIT_DATA_ROOT`/`BYBIT_FUNDING_ROOT` explicitly.

---

## 3. E2E blueprint for SMC_v4 (Bybit; BTC/ETH/BNB)

### 3.1 Principles and pipeline

Deterministic pipeline, no LLM in the loop (agent only reads reports/ledgers and proposes offline ideas):

`Bybit lake (bars+funding) → data quality/manifest → causal features + factor catalog → triple-barrier net-R labels (v4 geometry) → walk-forward/purged train → deterministic backtest (pure-python v4 simulator) → metrics/gates → immutable registry → paper/demo Bybit adapter (guarded)`

Non-negotiables:
- Universe `[BTCUSDT, ETHUSDT, BNBUSDT]`, venue Bybit `linear` perp, timeframe 15m (context 30m/1h/4h for features). Drop SOL everywhere (config/specs/tests/cross-sectional ranks).
- Frozen v4 geometry baseline: EMA20/50/96, ATR14/50, ATR ratio 0.45–2.00, vol SMA20, pullback 0.50×ATR, entry limit 0.20×ATR, SL `max(1.5×ATR14, 0.5%)`, TP1 1.5R **50% + breakeven**, TP2 2.0R, 3-loss/48-bar per-symbol cooldown, pending 3 bars, risk 1%, `max_concurrent_positions=3`, leverage 3×, maker 2.0 bps/taker 5.5 bps. Gate baseline: pin one `baseline_id` — recommend `v4_log_run` = `u_max 0.35 / c_max 0.40` per brief (`configs/params_log_run.yaml:24-25`, `backtest/smc_core.py:121`), with `v4_1_frozen` = `0.30/0.30` (`strategy/frozen_params.py:38-40`) selectable; min_score `{BTCUSDT:60, ETHUSDT:60, BNBUSDT:60}`.
- New ML layer only modifies the **entry filter / policy gate** via a `signal_fn`-style hook; sizing, exits, cooldown, portfolio cap stay frozen (mirrors SMC-E2E `E2E_V1_SPEC.md:9-14` and `bybit_lab/smc/simulator.py:192-199`). Label/backtest/live exit path must be identical (TP2 fill mode, breakeven, funding, timeout).
- Legacy OKX code stays untouched (`strategy/`, `backtest/`, `data/`, `v5/`); new code lives under `SMC_v4/e2e/` with no OKX imports/URLs.

### 3.2 Proposed package layout (`SMC_v4/e2e/`)

```
SMC_v4/e2e/
├── __init__.py
├── __main__.py                 # python -m e2e <cmd>
├── core/
│   ├── types.py                # Bar, Order, Fill, Position, SignalIntent, InstrumentSpec (stdlib only)
│   ├── interfaces.py           # DataSource, FeaturePipeline, LabelBuilder, SignalGenerator,
│   │                           # PortfolioConstructor, OrderRouter, RiskManager, ModelRegistry (Protocols)
│   ├── config.py               # E2EConfig/StrategyConfig/DataConfig/WindowConfig/ModelConfig/GateConfig, canonical hash, validate()
│   └── strategy.py             # Strategy.step(asof_ms) shared by research/backtest/paper/live
├── data/
│   ├── lake.py                 # BybitLakeLoader: BTC/ETH/BNB, 15m/30m/1h/4h, funding; env BYBIT_DATA_ROOT/FUNDING_ROOT; file layout <SYM>/<tf>/<SYM>_<tf>.parquet
│   ├── pit.py                  # PITTable + as-of merge (funding/HTF) keyed on close_ms
│   ├── quality.py              # invariants (monotone/dup/OHLC/vol/grid), defects.json, funding coverage, sha256 manifest
│   └── manifest.py
├── features/
│   ├── smc.py                  # v4 SMC features + evidential gate (port bybit_lab.smc.data.compute_raw_features; pure pandas/numpy; causal deque/vector parity test)
│   ├── panel.py                # ML feature panel: SMC 9 + raw returns/vol/range/time + funding + 1h/4h HTF + cross-sectional ranks (3 symbols), schema hash
│   └── factors.py              # Alpha158-style factor expression catalog/evaluator (pandas; optional screen export)
├── labels/
│   ├── triple_barrier.py       # per-bar per-direction net-R labels mirroring v4: limit entry t+1..t+3, SL conservative, TP1 50% limit + SL→entry, TP2 2.0R limit, fees/slippage/funding, maturity & uniqueness
│   └── manifest.py
├── models/
│   ├── base.py                 # FitArtifact contract: fit/predict/save/load; seed_all; torch threads=1
│   ├── gbdt.py                 # LightGBM meta-label/gate (lightgbm 4.7.0 available)
│   └── torch_policy.py         # optional MLP/TCN dual-head (torch 2.14.1+cpu available); lazy import
├── evaluation/
│   ├── windows.py              # monthly IS=days 1-15 / OOS=days 16-end; optional weighted pack; 4-bar purge/embargo; holdout isolated
│   ├── splits.py               # PurgedKFold, CPCV, walk-forward indices
│   ├── backtest.py             # pure-python v4 bar simulator (port bybit_lab.smc.simulator + add breakeven_after_tp1; max_concurrent=3; Bybit fees/funding; conservative intrabar default)
│   ├── metrics.py              # round metrics, Wilson LB, block-bootstrap LCB, Sharpe/PF/maxDD, PSR/DSR/PBO, MC
│   ├── gates.py                # L0 data/code, L1 research (trades≥40, PF>1.2, maxDD≤20%, EV LCB>0, month clusters≥6, funding valid), L2 robustness, L3 demo, L4 manual release
│   └── evaluate.py             # B0 frozen v4, B1 GBDT gate, B2 torch policy → summary.json/trades.csv/report.md
├── portfolio/constructor.py    # frozen v4 sizing: score-weighted batch, risk 1%, 0.90 margin pool, max 3 concurrent, Bybit qtyStep/minQty/minNotional, 3× leverage cap
├── risk/
│   ├── engine.py               # independent pre/post-trade RiskEngine + limits + audit jsonl
│   ├── circuit_breaker.py
│   ├── kill_switch.py          # dual-approval
│   └── drawdown.py
├── execution/
│   ├── state_machine.py        # PENDING_NEW/NEW/PARTIALLY_FILLED/FILLED/CANCELED/REJECTED/EXPIRED, ExecID dedupe
│   ├── reconciliation.py       # exchange snapshot reconcile; hold trading until clean
│   └── router.py               # SimulatedRouter / ShadowRouter / BybitDemoRouter (guarded, no live by default)
├── registry/
│   ├── registry.py             # immutable version dirs, sha256 manifest, atomic active pointer, rollback, 50 MiB cap
│   └── ledger.py               # SQLite WAL runs/trials (every trial increments N for DSR/PBO)
├── pipeline/
│   ├── cycle.py                # deterministic cycle: data→panel→labels→train/folds→backtest→gates→publish candidate
│   └── cli.py                  # argparse/typer CLI
├── adapters/okx_archive.py     # optional read-only bridge; never imported by default E2E path
└── tests/
    ├── test_data_quality.py, test_causality.py, test_labels_v4.py,
    ├── test_backtest_v4_parity.py, test_windows_purge.py, test_gates.py,
    ├── test_registry_ledger.py, test_config_validation.py, test_cli.py, test_live_guard.py
configs/
├── e2e_strategy_v4_bybit.yaml
├── e2e_env_backtest.yaml
└── e2e_env_demo.yaml
```

### 3.3 Key interfaces / contracts

```python
# e2e/core/interfaces.py (Protocols; stdlib-only module import)
class DataSource(Protocol):
    def bars(self, symbol: str, tf: str, start_ms: int, end_ms: int) -> "pd.DataFrame": ...
    def funding(self, symbol: str, start_ms: int, end_ms: int) -> "pd.DataFrame": ...
    def manifest(self) -> dict: ...  # paths + sha256 + row ranges + gaps

class FeaturePipeline(Protocol):
    version: str
    def transform(self, bars: Mapping[str, "pd.DataFrame"], funding: Mapping[str, "pd.DataFrame"]) -> Mapping[str, "pd.DataFrame"]: ...

class LabelBuilder(Protocol):
    def build(self, panel: Mapping[str, "pd.DataFrame"], geometry: dict) -> "LabelSet": ...  # net_r, win, entry_close_ms, outcome_close_ms, valid, funding_complete, uniqueness

class SignalGenerator(Protocol):
    def predict(self, features: Mapping[str, "pd.DataFrame"], asof_ms: int) -> Mapping[str, "SignalIntent"]: ...

class PortfolioConstructor(Protocol):
    def target_weights(self, intents: Mapping[str, SignalIntent], positions: Mapping[str, Position], equity: float) -> Mapping[str, float]: ...

class OrderRouter(Protocol):
    def submit(self, order: Order) -> str: ...
    def cancel(self, client_order_id: str) -> None: ...
    def on_fill(self, callback: Callable[[Fill], None]) -> None: ...

class RiskManager(Protocol):
    def pre_trade_check(self, order: Order) -> str | None: ...
    def post_trade_update(self, fill: Fill) -> None: ...
    def kill_switch(self) -> bool: ...

# ML hook into frozen v4 simulator (same contract shape as bybit_lab.smc.simulator.SMCBacktester):
#   signal_fn(symbol: str, i: int, ts_ms: int, backtester) -> (direction:int, priority:float, sl_dist:float, atr_sig:float) | None
#   direction in {-1,+1}; abstain -> None; sl_dist = max(1.5*ATR14, 0.005*close)
```

### 3.4 Config file shape (`configs/e2e_strategy_v4_bybit.yaml`)

```yaml
version: smc-v4-bybit-e2e-v1
baseline_id: v4_log_run              # or v4_1_frozen (u_max/c_max 0.30/0.30)
venue: BYBIT
category: linear
universe: [BTCUSDT, ETHUSDT, BNBUSDT]
timeframe: 15m
data:
  bars_root: /home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/bybit_perpetuals
  funding_root: /home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/funding_rate_bybit
  layout: "{symbol}/{tf}/{symbol}_{tf}.parquet"
  require_tfs: [15m, 1h, 4h]
  require_funding: true
geometry:                            # frozen v4 contract (validate() asserts)
  ema: [20, 50, 96]
  atr: [14, 50]
  atr_ratio: [0.45, 2.00]
  vol_sma: 20
  pullback_mult: 0.50
  entry_offset_atr: 0.20
  sl_atr_mult: 1.5
  sl_floor_pct: 0.005
  tp1_r: 1.5
  tp1_partial: 0.50
  breakeven_after_tp1: true
  tp2_r: 2.0
  min_score: {BTCUSDT: 60.0, ETHUSDT: 60.0, BNBUSDT: 60.0}
  u_max: 0.35                        # v4_log_run; frozen_params.py v4.1 has 0.30
  c_max: 0.40                        # v4_log_run; frozen_params.py v4.1 has 0.30
  max_belief_min: 0.50
  risk_pct: 0.01
  max_concurrent_positions: 3
  leverage: 3.0
  max_loss_streak: 3
  cooldown_bars: 48
  max_pending_bars: 3
fees:
  maker_bps: 2.0
  taker_bps: 5.5
  slippage_bps: 0.0                  # sensitivity: 0/2/5 bps
  include_funding: true
labels:
  type: triple_barrier_net_r
  tp2_fill_mode: limit               # v4 baseline limit; must equal backtest/live
  max_hold_bars: 0                   # 0 = no timeout (matches simulator)
windows:
  protocol: monthly_is_oos           # IS days 1-15, OOS days 16-end (UTC)
  purge_bars: 4
  embargo_bars: 4
  holdout_days: 2                    # once-only frozen evaluation
model:
  kind: gbdt                         # gbdt | torch_policy
  seed: 0
  threads: 1
  context_len: 64
gates:
  min_oos_trades: 40
  pf_gt: 1.2
  max_dd_pct: 20.0
  sharpe_gt: 0.0
  ev_lcb_block5d_gt: 0.0
  min_month_clusters: 6
  funding_costs_valid: true
```

### 3.5 CLI (`python -m e2e <command>`)

| Command | Purpose | On conda rdagent python? |
|---|---|---|
| `validate-config --strategy configs/e2e_strategy_v4_bybit.yaml [--env ...]` | fail-closed config load, geometry assertions, print config_hash | yes (pandas+pyyaml) |
| `data-check --strategy ... [--symbols BTCUSDT ETHUSDT BNBUSDT]` | verify bar/funding invariants, ranges, gaps, funding coverage, write `data_manifest.json` | yes |
| `build-panel --strategy ... --out reports/e2e/<run>` | causal SMC+ML feature panel + schema/dataset hash | yes |
| `build-labels --strategy ... --out ...` | triple-barrier net-R labels + maturity/uniqueness manifest | yes |
| `train --strategy ... --protocol monthly_is_oos --model gbdt\|torch_policy --out ...` | walk-forward fold training (purge/embargo, validation-tail threshold selection) | yes (lightgbm/torch installed) |
| `backtest --strategy ... --signal frozen_v4\|gbdt\|torch_policy --window <start> <end> --out ...` | v4 pure-python simulator, writes rounds/trades/equity/signals | yes |
| `gates --run ...` | L0/L1/L2 gate report from artifact files (fail-closed) | yes |
| `register --run ... --registry reports/e2e/registry` | immutable publish/verify; never auto-activates | yes |
| `cycle --strategy ... --out ...` | deterministic full pipeline (no LLM) | yes |
| `infer --artifact <registry ver> --asof <ms> --demo-only` | decision JSON with risk guard; never places orders | yes |
| `paper --strategy ... --replay-from <ms>` / `live --strategy ... --demo [--allow-live]` | same Strategy/RiskEngine via ShadowRouter/BybitDemoRouter; guarded by env flags | paper yes; live requires explicit `E2E_DEMO=1`/`E2E_ALLOW_LIVE=1` |

### 3.6 Artifact / report layout

```
reports/e2e/
├── <run_id>/
│   ├── config.json                  # config_hash, baseline_id, git sha
│   ├── data_manifest.json           # parquet/funding paths, sha256, row counts, ranges, gaps, tfs
│   ├── feature_manifest.json        # FEATURE_NAMES, schema_hash, panel sha256
│   ├── labels_manifest.json         # geometry, tp2_fill_mode, include_funding, n_valid, maturity
│   ├── folds/fold_<k>/{model.*, metrics.json, oos_trades.csv, oos_rounds.csv, equity_curve.csv}
│   ├── signals.csv, trades.csv, rounds.csv, equity_curve.csv
│   ├── summary.json                 # B0/B1/B2 metrics by stage/split
│   ├── gate_report.json             # each gate: name, value, threshold, pass; overall pass
│   └── report.md                    # human summary (net PnL/fees/WR first, then diagnostics)
├── registry/
│   ├── <version>/{manifest.json, config.json, model.*, metrics.json}
│   └── active.json                  # null until explicit human activation
└── ledger.sqlite3                   # runs + trials (multiple-testing count)
```

### 3.7 Reuse / adaptation matrix

| Existing code | What it does | How to reuse in `SMC_v4/e2e/` | What breaks / must change |
|---|---|---|---|
| `SMC_v4/backtest/smc_core.py` | causal `SMCFeatures` (deques) + `EvidentialFilter` (OKX 15m replicas) | Port `SMCFeatures.update/compute` + gate math into `e2e/features/smc.py` (pure python/numpy); keep `smc_core.py` untouched as OKX archive; optional parity test imports it only if polars present | Top-level `import polars` (`:11-12`) fails on conda python; reads OKX `futures_swap` lake (`:14-15, :141-146`); defaults `u_max=0.35,c_max=0.40` vs frozen 0.30/0.30 — make gate params explicit |
| `SMC_v4/backtest/smc_backtest.py` | Nautilus OKX repro (4 symbols, 2026-10-02..15) | Do not import; use its scenario/params as reference for parity expectations | Requires `nautilus_trader` (`:27-39`), polars, OKX venue, SOL matrix; unavailable on conda python |
| `SMC_v4/strategy/frozen_params.py` + `configs/frozen_params.json` | frozen v4 contract + `validate()` | Reference geometry constants; `e2e/core/config.py` asserts same values (with explicit baseline variant for `u_max/c_max`) | 4 OKX symbols incl. SOL; max_concurrent=4; gate 0.30/0.30 vs brief 0.35/0.40 |
| `SMC_v5_for_BYBIT/bybit_lab/smc/data.py` | Bybit loader + invariant checks + vectorized causal SMC features | Copy/adapt into `e2e/data/lake.py` + `e2e/features/smc.py`; set default root to `/home/da/iflow/database/.../bybit_perpetuals`, symbols to 3, file naming `<SYM>_<tf>.parquet` | `specs.py` default path nonexistent; `SYMBOLS` still includes SOL (`:23`); `load_features` cache under shared root |
| `bybit_lab/smc/specs.py` | Bybit instrument specs/sizes/fees/floor_to_step | Copy into `e2e/data/instruments.py` (focus on 3 symbols; keep `INSTRUMENT_SPECS` fields, fees 2.0/5.5 bps) | Remove SOL; path/env defaults |
| `bybit_lab/smc/params.py` | `StrategyParams` + hash + gate grid + exit switches | Copy into `e2e/core/params.py`; add `breakeven_after_tp1: bool=True`, `tp1_fraction=0.50`, `max_concurrent_positions=3`; keep `u_max/c_max/min_score` retrainable | v5 defaults `tp1_fraction=0.30`, no breakeven, max 4 |
| `bybit_lab/smc/simulator.py` | fast bar simulator with `signal_fn` hook, exits, fees, cooldown, batch portfolio | Copy into `e2e/evaluation/backtest.py`; add breakeven-after-TP1 stop move; default conservative intrabar; keep frozen geometry/timing | Needs breakeven logic; `MarketData.from_frames` requires identical close_ms grids (our 3 symbols align exactly); TP2 default limit vs v5 market switch |
| `bybit_lab/smc/purge.py`, `causality.py`, `metrics.py`, `rolling.py` | purge/embargo, mutation tests, round metrics/Wilson, monthly blocks | Copy into `e2e/evaluation/` (splits/metrics/gates); reuse mutation test ideas for `test_causality.py` | Import paths (`bybit_lab` vs local); align gate thresholds with blueprint |
| `SMC_v5_for_BYBIT/bybit_lab/smc/nautilus_engine.py` | Nautilus Bybit backtest | Optional CI-only parity job; not required for E2E local run | `nautilus_trader` absent here |
| `SMC-E2E/smc_e2e/core/*`, `risk/*`, `execution/*`, `registry/*`, `ledger.py`, `evaluation/*` | 4-env 6-interface rebuild, risk engine, state machine, registry/ledger, metrics/splits | Reference/adapt (copy clean subsets) into `SMC_v4/e2e/`; keep stdlib-only core boundary test | Its bootstrap/specs default path wrong; runbook venv absent; don't import sibling repo at runtime |
| `SMC-E2E/ml/*` | 41-feature panel, triple-barrier labels, policy models, gates, scaling | Reference for `e2e/features/panel.py`, `e2e/labels/triple_barrier.py`, `e2e/models/*`, `e2e/evaluation/gates.py`; adapt geometry to v4 (TP1 50% + breakeven) | v5 geometry (TP2 market, TP1 30%, no breakeven); funding window docs stale; torch present but no GPU |
| `SMC_v4/research/factor_mining.py` | Alpha158-style expressions evaluated on Binance `futures_um` + SMC trades | Borrow expression list (`research/alpha158_expressions.json`) and screening concepts into `e2e/features/factors.py` | Uses `polars` and Binance lake; 4 symbols; in-sample threshold rules differ |

### 3.8 Runtime / environment matrix (verified on this host)

| Package/tool | `conda rdagent` (Python 3.10.22) | `conda rdagent4qlib` (3.10.22) | Note |
|---|---|---|---|
| pandas/numpy/pyarrow | yes (2.3.3 / 2.2.6 / 25.0.1) | yes | base E2E stack |
| pytest | **yes 9.2.0** | no | brief said "no pytest" — incorrect |
| lightgbm / sklearn | yes (4.7.0 / 1.7.2) | yes | B1 model |
| torch | yes 2.14.1+cpu | yes | B2 policy (CPU only, deterministic seeds/threads=1) |
| pyyaml/scipy/matplotlib/requests | yes | yes | config/report |
| polars | **no** | no | do not depend on it in new E2E |
| nautilus_trader | **no** | no | pure-python simulator is local engine of record; Nautilus parity external |
| qlib | no | yes | `rdagent` not in `rdagent4qlib`; no env has both |
| rdagent | yes 1.0.0 (namespace; console script works) | no | offline only, not in deterministic loop |

### 3.9 Tests (pytest, run on conda python; no network, tmp dirs only)

- Data: exact grid/dup/OHLC/volume validation on 3 symbols × 4 TFs; funding coverage 8h/gaps; manifest sha256 stable; SOL rejected if configured.
- Causality: feature future-mutilation test at probe bars (mutate bars > t, features at ≤ t unchanged); PIT funding as-of test; no partial/unclosed bar use.
- Labels: v4 geometry tests — TP1 50% then breakeven hit returns ~+0.5R net of fees; TP2 2.0R; conservative SL-first when both touched; funding applied only inside holding window; maturity `outcome_close_ms <= cutoff`; label uniqueness.
- Backtest parity: pure-python v4 simulator vs hand-computed synthetic OHLCV fixtures (limit fill only t+1..t+3, TP1 partial + breakeven, TP2, cooldown 3 losses/48 bars, max 3 concurrent, qty step/minNotional); optional Nautilus/SMC_v5 comparison skipped if nautilus/polars missing.
- Windows/gates: purge/embargo boundary trim; holdout never enters selection/scaling; gates fail-closed when funding coverage missing; registry tamper rejection & no auto-activation; CLI config hash/exit codes; live/paper guard refuses unless `E2E_DEMO=1`/`E2E_ALLOW_LIVE=1`.

### 3.10 Anti-lookahead / anti-leak design notes and risks

1. **Bar timing**: lake `timestamp` is bar-open UTC ms; decision only at `close_ms = timestamp + 900_000`. Features at bar i use bars ≤ i; orders placed at close i fill only bars i+1..i+max_pending_bars; no same-bar entry/exit (matches `bybit_lab/README.md:22-23`, `simulator.py:4-5`). Reject rows with `close_ms > asof_ms`.
2. **Labels vs trade path parity**: label generator and simulator must share one geometry config: entry limit 0.20×ATR (t+1..t+3), SL `max(1.5×ATR14,0.5%)`, TP1 1.5R 50% + SL→entry, TP2 2.0R (same `tp2_fill_mode`), maker/taker fees, funding inside `[entry, exit)`, conservative intrabar. Any mismatch (like SMC-E2E's old 96-bar timeout/TP2 market vs limit issue, `E2E_ARCHITECTURE.md:33-35`) invalidates labels.
3. **Purge/embargo & maturity**: only labels with `outcome_close_ms <= cutoff - 4 bars` enter fit; trim 4 bars at every train/val/test boundary; holdout evaluated once for a frozen candidate; threshold selection only on causal validation tail ending at cutoff; all trials recorded in ledger (multiple-testing N for DSR/PBO).
4. **Funding semantics**: `ts_event` settlements every 8h; charge only settlements whose timestamp lies strictly inside position holding interval; fail closed (`funding_complete=false` → `INVALID_COSTS`) if any evaluated round lacks coverage. Current lake funding covers full bar history (2021-12-21..2026-12-24, 0 gaps); do not reuse stale docs' 2025-09-10 window.
5. **Cost model**: Bybit maker 2.0 bps / taker 5.5 bps per leg (verified in SMC_v5 `specs.py:54-59`, `bybit_lab/README.md:29-30`); evaluate slippage sensitivity 0/2/5 bps; report net PnL/PF/expectancy after fees first, win rate as diagnostic (lesson from `docs/LESSONS_TP_FITTING.md:17-21, 46-54`).
6. **Parameter ambiguity risk**: two gate baselines coexist (0.30/0.30 vs 0.35/0.40), max concurrent 4 vs 3, v4 vs v5 exits. Config must require explicit `baseline_id`, hash every parameter, and fail closed on unknown keys; never let training mutate frozen geometry (only gate params/weights/factor selection may be learned, and only via new version + gates).
7. **Registry/live safety**: immutable sha256 registry; manual activation; demo-only inference guard; no secrets in repo; live adapter rejects unless explicit env unlock; paper/shadow walks the same Strategy/RiskEngine; no automatic live promotion.
8. **Data/scale limits**: only OHLCV 15m/30m/1h/4h + 8h funding (no L2/book/funding intra-interval); 15m OHLC cannot order intra-bar wicks → conservative SL-first default; 3-symbol cross-sectional ranks are tiny (rank over 3 values), keep cross-asset features simple; CPU-only torch.
9. **Residual leakage traps**: `bfill`/centered rolling/negative shift; fitting scalers or thresholds on full sample; using `datetime` derived from bar open+close inconsistently; merging HTF bars before their close (`merge_asof` must use HTF `close_ms`, as SMC_v5 `load_higher_tf` notes); using current forming bar from a live venue; using position sizing that depends on final label outcome.

---

## 4. Prior-agent claims audit (anti-hallucination spot check)

| Claim / artifact | Source | Status | Evidence |
|---|---|---|---|
| "qlib 0.9.7 + RD-Agent 1.0.0 已装（研究环境）" | `SMC_v4/README.md:142`, `research/RDAGENT_STATUS.md:9-10` | **SPLIT/MISLEADING on this host** | conda `rdagent` env: rdagent 1.0.0 yes, qlib **False**; `rdagent4qlib` env: qlib True, rdagent **False**; no env with both |
| `fin_factor --loop-n 1` "端到端完成" with annual +12.87%, IR 0.789 | `research/RDAGENT_STATUS.md:73-80` | **CONTRADICTED within same doc** | Same lines report IC/RankIC = **nan** (LGBM constant); later `:92-102` gate IS 39.93 / OOS 43.24 FAIL; 3-loop summary `research/rdagent_run/rdagent_3loops_summary.json` reports IC 0.0031/0.0309/0.0372 and `pass_55_55=true` (different method: top-20% per split, 11,032 backtest round trips) |
| 3-loop passing factors are reproducible here | `research/rdagent_run/rdagent_combo_gate.json` | **[UNVERIFIED]** | Points to `/opt/rdrun_auto5/git_ignore_folder/RD-Agent_workspace/.../combined_factors_df.parquet`; those parquet files are not present on this host |
| Local independent factor mining passed 55/55 | `research/mining_summary.json` | **FAIL attested** | `selected_factors=[VMA5]`, `auc_is 0.5276`, `auc_oos 0.4988`, filtered IS 47.59% / OOS 44.46%, `pass_55_55: false` |
| v4 gate params are `u_max=0.35/c_max=0.40` | test brief; `configs/params_log_run.yaml:24-25`; `backtest/smc_core.py:121`; `backtest/smc_backtest.py:504-505` | **CONFLICT** | `strategy/frozen_params.py:38-40, 95-96`, `configs/frozen_params.json:19-20`, live `strategy/smc_live_trader_logparams.py:1196-1197` use **0.30/0.30** (`v4.1.0-dirichlet-pretrained-0.30`) |
| 0.30/0.30 gate performance comes from a 0.30/0.30 backtest | `docs/LESSONS_TP_FITTING.md:64-75` | **Self-corrected** | Doc states 138 IS / 35 OOS were **post-hoc filtered** from 0.35/0.40 trades; direct 0.30/0.30 run ~1,002 trades; rule: must re-backtest with deployed gate |
| TP1 0.75R gives 56% win rate | `docs/LESSONS_TP_FITTING.md:9-21` | **Gross-vs-net trap documented** | Gross WR 56.29/57.51%, net WR 51.37/53.90%, net PnL -49,303/-22,188; target met only before fees |
| SMC_v5 universe is BTC/ETH/BNB | `SMC_v5_for_BYBIT/README.md:3` | **MISMATCH in code** | `SMC_v5_for_BYBIT/bybit_lab/smc/specs.py:23` still `SYMBOLS = [BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT]` (SMC-E2E `specs.py:27` fixed to 3) |
| SMC-E2E measured table (B0/B2 OOS EV) | `SMC-E2E/docs/E2E_ARCHITECTURE.md:72-89` | **[UNVERIFIED]** | References `stage_artifacts/summary.json`; directory absent in fresh clone |
| SMC-E2E tests run per runbook | `SMC-E2E/docs/REBUILD_RUNBOOK.md:24-33`, `README.md:65-70` | **PATH STALE** | `/home/da/.venvs/e2e/bin/python` does not exist; with conda python, `smc_e2e` imports and 3 test files give 94 passed (verified) |
| SMC_v5 Bybit 15m lake is 175,295 bars ending 2026-12-21 19:00 | `SMC_v5_for_BYBIT/bybit_lab/README.md:6` | **STALE** | Actual lake: 175,493 bars, 2021-12-21 19:30 → 2026-12-23 20:30 UTC |
| Bybit funding starts 2025-09-10 | `SMC-E2E/docs/E2E_ARCHITECTURE.md:25-32`, `refresh_funding_summary.json` | **STALE** | Current funding parquet/manifest: 5,490 rows from 2021-12-21 00:00 with 0 gaps (`funding-backfill-manifest.json`) |

---

## 5. Open decisions for the user (before implementation)

1. Pin `baseline_id`: `v4_log_run` (`u_max 0.35 / c_max 0.40`) as brief states, or `v4_1_frozen` (`0.30/0.30`) as `strategy/frozen_params.py` states? (Recommend exposing both, with explicit id + hash in every artifact.)
2. Confirm `max_concurrent_positions=3` for the 3-symbol universe (v4 files say 4; brief says 3).
3. Confirm v4 exit semantics for labels/backtest/live: TP1 1.5R 50% limit + breakeven stop move, TP2 2.0R **limit** (v4) vs v5 market TP2; must be one identical path everywhere.
4. NautilusTrader parity: acceptable to make pure-python v4 simulator the local engine of record and treat Nautilus parity as an optional external CI job (no nautilus on this host)?
