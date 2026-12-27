# Multi-agent study & discussion record (2026-12-26)

The work was organised with three parallel **herdr** panes running independent
omp agents plus the captain (this session):

| herdr agent | Pane | Role in round 1 (study, read-only) | Round 2 (cross-review) |
|---|---|---|---|
| `arch-tutorial` | `w2:p2` | Studied RD-Agent tutorial ch.4 (quant case + practical cases) and designed the E2E blueprint | `round2_arch-tutorial.md`: challenged baseline/exits/walk-forward/model decisions |
| `audit-conv` | `w2:p3` | Audited the 9.2 MB prior SMC_Bybit conversation archive against real artifacts | `round2_audit-conv.md`: anti-hallucination / anti-leak / gate checklist |
| `scout-bybit` | `w2:p4` | Audited the Bybit lake/funding/instrument specs and SMC_v4/v5 code reuse map | `round2_scout-bybit.md`: cross-checked data, paths, fees and contract mismatches |

Raw reports (copied verbatim): `docs/agent_reports/01_tutorial_e2e_arch.md`,
`02_conversation_audit.md`, `03_bybit_data_scout.md`, `round2_*.md`.
Detailed audit copy: `docs/E2E_CONVERSATION_AUDIT.md`.

## Key facts established by the study

1. **Tutorial ch.4** describes a manual 10-stage loop (data → cleaning → factor
   engineering → factor screening → model training → signal → portfolio → risk →
   execution → attribution → optimization).  Its CLI examples
   (`rdagent fin_factor --config ...`) and YAML keys do not exist in installed
   RD-Agent 1.0.0 (real flags: `--path --step-n --loop-n --all-duration`); its
   backtest numbers are labelled illustrative; its `bfill()` cleaning leaks
   future data.  The concepts (factor IC screening, model comparison, explicit
   risk layer, attribution/report, single driver) were adopted, the
   schematic/leaky code was not.
2. **Bybit data** (verified directly from parquet, not the stale manifest):
   BTC/ETH/BNB 15m = 175,493 bars 2021-12-21 19:30 → 2026-12-23 20:45 UTC,
   0 gaps/dups; 1h/4h end 2026-12-22; funding 5,490 rows 2021-12-21 00:00 →
   2026-12-24 16:00 UTC, 8h, 0 gaps.  SOL funding is only from 2025-09-10 and
   SOL is dropped from the universe.  Bybit linear-perp specs and maker
   2.0 bps / taker 5.5 bps verified against public instruments-info and the
   demo trades CSV.
3. **Prior conversation audit**: no wholesale fabricated headline numbers were
   found, but several overclaims / stale artifacts must not be reused: 73.05%
   was in-sample training win rate (clean OOS ≈ 40.5%); the withdrawn 29-block
   pair protocol still leaks in old tests/docs; "expanding IS 50.4%" is not
   out-of-sample; demo reconciliation "16 rounds / 56.25%" is a grouping
   artifact (true unique positions 12); the Nautilus same-bar test does not
   actually cross bar 1; GAMMA exact numbers/TLA+ states are unverifiable from
   persisted artifacts.  The NO-GO conclusion (0/58 gate, OOS net negative) is
   corroborated.
4. **SMC_v4 has two historical gate configs**: `v4_1_frozen` (0.30/0.30, live +
   `configs/frozen_params.json`) and `v4_log_run` (0.35/0.40,
   `params_log_run.yaml` + `backtest/smc_core.py`).  v4 exits are market
   `reduce_only` (taker) for SL/TP1/TP2; v5 limit exits do not apply.
   `max_concurrent_positions` was 4 in legacy v4 files and is set to 3 for the
   3-symbol universe as an explicit, versioned deviation.

## Decisions frozen after the cross-review

- Baseline default `v4_1_frozen`, alternative `v4_log_run`; `validate_config()`
  asserts exact universe/venue/naming/geometry for known baselines and rejects
  SOL, unknown keys, geometry drift and non-contiguous walk-forward steps.
- Funding window unified to `[entry_close_ms, exit_close_ms)` in labels and
  simulator (long pays positive); funding required and checked per round.
- Training/validation labels must satisfy `outcome_close_ms <= cutoff -
  (purge_bars + embargo_bars)*15m` and `filled & valid & funding_complete &
  features_complete`; `matured_mask` defaults to `require_valid=True`.
- Threshold chosen on validation only; folds with insufficient validation
  trades abstain (`insufficient_val`); test windows never used for fitting or
  selection; continuous OOS span for drawdown/Sharpe.
- Gates fail closed: strict `> 0` block and month-cluster bootstrap LCB,
  PF ≥ 1.2, maxDD ≤ 20%, Sharpe ≥ 0, positive fold ratio ≥ 0.5, funding
  completeness, `fold_stats` mandatory; registry manual activation only.
- Data audit revalidates files directly and records sha256 (manifest/audit on
  disk are stale); `config_hash` excludes machine-specific roots.
- Bybit execution seam defaults to demo + dry-run; live mainnet blocked unless
  `E2E_ALLOW_BYBIT_LIVE=1`; payload uses canonical `BTCUSDT` symbol while
  Nautilus ids use `BTCUSDT-LINEAR.BYBIT`.

## Round 3 (after user update + PDF discussion)

User follow-up (2026-12-26):
- `u_max` / `c_max` are **non-frozen** and may be changed by ML/research
  training (no longer validated against 0.30/0.30 or 0.35/0.40 baseline ids).
- Adopt SMC v5 exits from `SMC_v5_for_BYBIT@automation/deterministic-research-loop`
  (cloned to `/tmp/smc_v5_auto`): TP1 1.5R limit maker 30%; TP2 2.0R market
  taker 70%; SL market taker; after TP1, if price trades beyond TP1 without
  TP2, the first pullback closes remaining 70% at TP1 (fallback, taker /
  stop-market at TP1); original SL stays (no breakeven).
- Sync the new requirements and the 87-page `分支 · E2E量化交易和scaling law.pdf`
  discussion to the three workspace agent panes (`arch-tutorial`, `audit-conv`,
  `scout-bybit`).

Agent round-3 findings:
- `arch-tutorial` (`docs/agent_reports/round3_arch-tutorial.md`): V5 live
  (`live/bybit_smc_v5_live.py`) is the correct reference; do not copy V5
  simulator/labels bugs (same-bar TP1+TP2 maker TP2, no funding in port_strategy,
  hard-coded 8h); fix labels fee bug (maker/taker) before enabling TP1 limit;
  release candidates from the prior gate before ML training; update execution
  helpers; V5 fail-open items (`ml/evaluate.py` fallback to native SMC,
  `ml/gates.py` funding default OK, off-grid funding not rejected) must not be
  ported; PDF gaps: NautilusTrader 2.x BacktestNode authority, 1m/tick/L2, Trace/
  Replay evidence, locked holdout, DSR/PBO.
- `audit-conv`: dynamic `u_max/c_max` requires train/val-only selection,
  per-fold freeze/hash/ledger and multiple-testing correction (DSR/PBO);
  V5 live/sim parity checks (same-bar TP1+TP2 taker, SL+TP ordering, fallback
  arming, gap, partial fills) are required; 15m OHLCV cannot claim exact live
  fills; 58-month NO-GO means results are not directly comparable after
  universe/exit/funding changes; NautilusTrader 2.0.0rc11 claim is already
  stale — PyPI shows 2.0.0rc12 uploaded 2026-12-26, latest stable 1.231.0.
- `scout-bybit`: V5 `ml/labels.py` funding window/expected-count bugs remain;
  `bybit_lab/smc/simulator.py` has no funding at all; smc_e2e uses a different
  funding window/price convention; current lake has no 1m/tick/L2/MarkPrice;
  concrete minimum change list matches the implemented edits (config non-frozen
  gate, candidate envelope, V5 labels/simulator, pipeline per-fold selection,
  execution helpers, fail-closed governance).

PDF discussion calibration (`分支 · E2E量化交易和scaling law.pdf`, 8 turns):
- Main arc: scaling-law concepts → open-source E2E tools (TorchTrade etc.) →
  SMC_v4 E2E architecture → deterministic LLM-free loop → NautilusTrader +
  RDAgent + local/Kaggle → NautilusTrader 2.x/Nautech repo survey → five-layer
  observability/evidence chain.
- Adopt: research/execution/compute/governance separation; RDAgent only emits
  ExperimentSpec and cannot modify gates/risk/holdout; NautilusTrader as the
  single backtest/execution semantics authority; 1m/TradeTick/QuoteTick/L2 for
  realistic fills; real funding settlement (no double counting); fail-closed
  coverage; evidence trace (cycle/experiment/task/run/artifact IDs; agent
  requested vs tool executed vs remote complete vs local verified); light
  SQLite/JSONL/Parquet first, no heavy platform on 1vCPU/1GB VPS.
- Watch: version claims go stale quickly (rc11 → rc12 on 2026-12-26);
  third-party repo stats/features need verification; financial scaling law is
  not LLM scaling law (Sharpe/EV need empirical curves, multiple seeds,
  non-stationarity, costs; no power-law assumption); avoid over-engineering
  DreamerV3/MLflow/Hydra/Prometheus before a trustworthy baseline; avoid
  multiple-testing inflation from large grids/seeds; RDAgent is not an E2E
  trading model; do not run engine migration, model experiments and agent
  automation simultaneously.

Implemented in this round: see CHANGELOG `e2e-bybit-0.2.0` and new runs
`reports/e2e/bybit_v1_v5` / `reports/e2e/bybit_v4_logrun_v5` (both REJECT;
B1 1,845 trades, net −60,470.98, EV −32.78, PF 0.923, maxDD 71.47%).

## Round 4 (PDF next steps + protected governance / 1m / Nautilus v2 / holdout)

The three workspace panes were synced with the new requirements and the
87-page PDF discussion; all three produced read-only round-4 reports:
`docs/agent_reports/round4_arch-tutorial.md`,
`round4_audit-conv.md`, `round4_scout-bybit.md` (raw copies in
`.herd-e2e/out/`).

User request:
- Deeply discuss the PDF 8-turn conversation and latest version changes.
- Turn the next recommendations into an implementation spec:
  1m/Tick data completion, NautilusTrader v2 Bybit parity, locked holdout.
- Build protected directory + independent Gatekeeper; agents must not modify
  Gate/risk/cost/holdout.

Implemented this round (see `docs/E2E_NEXT_STAGE_SPEC.md`):
- **Protected governance**: installed root-owned immutable
  `/opt/smc-governance` (policy/v1 costs/risk/gates/universe/holdout + LOCK +
  standalone stdlib `gatekeeper.py` + append-only `state/audit.jsonl` +
  root-only `state/holdout_vault`). Verified `da` cannot write policy/LOCK or
  truncate audit log. `smc_e2e/governance.py` invokes Gatekeeper for
  ExperimentSpec preflight and post-run verification; `run_e2e` now fails
  closed if Gatekeeper rejects.
- **Gatekeeper**: independently recomputes metrics/gates from `trades_*.csv`,
  checks manifest/config/data sha256, protected config blocks, frozen
  strategy, fold gates, holdout bounds, ExperimentSpec allowlist, required
  columns and funding coverage; has append-only audit records.
- **Locked holdout**: `H1_2026-12-25_2027-12-24`, half-open
  `[2026-12-25T00:00:00Z, 2027-12-25T00:00:00Z)`, max 1 evaluation, no unlock
  created. Research loaded bars/funding are trimmed at cutoff; Gatekeeper
  rejects research runs/specs touching holdout; holdout_evaluation requires
  root-owned unlock + spec and skips the research data-boundary check; prior
  passing holdout eval audit records count toward max_evaluations.
- **1m/Tick data**: added `smc_e2e/data/bybit_next.py` + CLI `fetch-1m` /
  `tick-archive`; real 1m sample downloaded for BTC/ETH/BNB (3 × 5,760 bars,
  2026-12-20..2026-12-24, 0 gaps) with fixed Bybit `(start, end]` pagination,
  forming-bar exclusion, coverage check, fail-closed invalid output; tick
  recent-trade snapshot and archive-day loader are research-guarded (refuse
  holdout timestamps); archive tests use gzip fixture. Full 5y 1m backfill and
  mark/funding sync remain specified-pending.
- **NautilusTrader v2**: isolated env `/home/da/.venvs/nautilus-v2` (Python
  3.14.4, `nautilus_trader==2.0.0rc12`); `nautilus_v2_preflight.py` runs real
  `BacktestEngine` fixtures for BTC/ETH/BNB: limit-maker entry @99.0 and
  market-taker exit, commissions match Bybit 2.0/5.5 bps exactly; Bybit
  adapter configs/factories and BacktestNode import; report
  `reports/nautilus_v2_preflight.json` PASS. Full V5 TP1/TP2/SL/fallback/
  funding parity remains specified-pending (not claimed).
- **Bug fixes from round-4 audit**: TP1 fallback adverse gap now fills at open
  in labels + simulator (+ tests); holdout end boundary includes 2027-12-24
  (end 2027-12-25T00:00:00Z); holdout_evaluation no longer fails on research
  data_before_holdout; funding_complete column missing/unparsable is now
  fail-closed; max_evaluations enforced via audit counter; 1m forming bars
  excluded; 1m audit coverage enforced.
- **Tests**: 51 passed (includes governance/holdout/tamper/1m/tick tests).

Agent round-4 consensus / cautions:
- `arch-tutorial`: current V5 exits/non-frozen gate are real progress, but
  before scaling, fix gate-tuning selection bias/DSR/PBO, funding event
  model, fail-closed ledger/registry, and Nautilus authority; 1m/tick and
  Nautilus parity should not be conflated with complete parity.
- `audit-conv`: future-only holdout is correct (historical data contaminated);
  sudo/immutable residual threat must be documented; Gatekeeper needs
  independent recomputation and no fail-open on funding/columns; 2.0.0rc12 is
  RC, never real funds; multiple-testing correction required.
- `scout-bybit`: verified Bybit kline/mark/funding/recent-trade/archive limits
  and sizes; identified holdout end/eval-mode/max-evaluations/funding-column/
  1m forming-bar/coverage/fail-closed issues (all fixed), V5 defects must not
  be copied, full multi-year tick archive is hundreds GB-TB (pilot/streaming
  only).
- PDF calibration still holds: LLM/Agent never in execution/Gate; RDAgent only
  emits ExperimentSpec; Nautilus is target authority after parity; 15m OHLCV
  results are research approximations; scaling law must be empirically tested
  on net EV/PF/DD, not assumed for Sharpe/EV.

## Remaining open items (not blockers for this delivery)

- Locked multi-month holdout + DSR/PBO multiple-testing correction.
- NautilusTrader Bybit parity run on multiple months (no nautilus_trader in the
  research env; pure-python simulator is the local engine of record).
- Refresh 1h/4h tail to match 15m freshness before live/forward use.
- Second model family / net-R regression arm / uniqueness weights / calibration.
