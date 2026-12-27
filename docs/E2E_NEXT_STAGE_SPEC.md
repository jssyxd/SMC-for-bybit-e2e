# SMC E2E Next-Stage Implementation Spec

Status date: 2026-12-26/27 UTC. Scope: Bybit linear perpetuals, **BTCUSDT /
ETHUSDT / BNBUSDT**, deterministic LLM-free research loop.

This document turns the next-stage recommendations from the 87-page
`分支 · E2E量化交易和scaling law.pdf` discussion and the round-4 multi-agent
audits into an executable specification with explicit done / pending status.

## 0. Current implementation status

| Item | Status | Evidence |
|---|---|---|
| V5 exits in labels/simulator (TP1 limit maker 30%, TP2 market taker 70%, SL market, TP1 fallback stop-market, no breakeven) | **Done** (+ adverse-gap fallback fix this round) | `smc_e2e/labels/triple_barrier.py`, `backtest/simulator.py`, `tests/test_labels_simulator.py` |
| Non-frozen `u_max/c_max` per-fold gate selection | **Done** (monthly nested IS/OOS lookback windows + DSR/PBO diagnostics; protected Gate/risk/cost/holdout unchanged) | `smc_e2e/selection_validation.py`, `smc_e2e/evaluation/overfitting.py`, `configs/e2e_bybit.yaml` |
| Protected root-owned governance policy + immutable files + append-only audit log | **Done** | `/opt/smc-governance` |
| Independent standalone Gatekeeper (recomputes metrics/gates, checks config/data/manifest/holdout/spec) | **Done** | `/opt/smc-governance/gatekeeper.py`, `smc_e2e/governance.py` |
| Locked future holdout policy + research boundary guard + one-evaluation unlock rule | **Done** (no unlock issued; no evaluation run) | `/opt/smc-governance/policy/v1/holdout.json` |
| Full research backfill 1m + mark + funding + manifest | **Done**: BTC/ETH/BNB each 2,635,200 1m bars + 2,635,200 mark bars + 5,490 funding rows; 9 files all ok; 0 gaps/dups; ~827 MB staging | `smc_e2e/data/bybit_backfill.py`, `data_staging/data-manifest.json`, `audit-data` PASS |
| 1m integration into labels / simulator / backtest | **Done**: `execution_timeframe: 1m`; monthly nested E2E run `reports/e2e/bybit_1m_monthly_v1` Gatekeeper PASS (B0 10,730 trades / EV −9.31 / PF 0.861; B1 1,871 trades / EV −36.57 / PF 0.905; B1 REJECT; DSR/PBO diagnostics reported); labels/simulator parity tests | `smc_e2e/labels/triple_barrier.py`, `backtest/simulator.py`, `selection_validation.py`, `evaluation/overfitting.py`, `pipeline/e2e.py`, `tests/test_1m_integration.py` |
| Tick trade archive loader + recent-trade snapshot guard | **Done** (research-guarded; full 5y tick backfill intentionally not run) | `load_tick_archive_day`, `write_tick_snapshot`; unit tests with gzip fixture |
| Full trade-tick + L2 archive backfill (resumable slice/day) | **2-year full history backfilled**: 2024-12-01..2026-12-25 (754 days × 3 symbols): 2,262 raw L2 ob500/ob200 zips 389.17 GB, 2,262 daily tick files 3,197,336,417 rows (+9 legacy 2024-04 tick files); manifest **4,536 files / 3,305,311,058 rows / 491.06 GB / all_ok=true**; production slice also has parsed full-delta L2 + top-20@1s snapshots (2024-04-02 12h, 99,096,814 rows). | `smc_e2e/data/bybit_tick_l2.py`, CLI `backfill-tick-l2`, `audit-tick-l2`, `reports/tick_l2_manifest.json` |
| NautilusTrader v2 production `BacktestNode` + `ParquetDataCatalog` run | **Done** (12h real-data proof): 15 rounds, win 46.67%, net +978.02, EV +65.20, PF 1.141, maxDD 4.65%; 664 fills incl. partials; account PnL reconciles; Python 1m ref 16 rounds / +1,000.68 / EV +62.54 / PF 1.146 / maxDD 3.55%; funding matches. | `smc_e2e/parity/nautilus_prod_prep.py`, `nautilus_prod_backtest.py`, `reports/nautilus_prod_2024-04-02T07_19/report.json` |
| NautilusTrader v2 isolated env + Bybit instrument/fee smoke/parity preflight | **Done** (`nautilus_trader==2.0.0rc12`, Python 3.14.4, real BacktestEngine fills for 3 symbols) | `/home/da/.venvs/nautilus-v2`, `smc_e2e/parity/nautilus_v2_preflight.py`, `reports/nautilus_v2_preflight.json` |
| Full V5 order-state + funding settlement Nautilus parity | **Done** (10 deterministic 1m fixtures + version pin, real BacktestEngine vs Python 1m label reference, 11/11 checks PASS) | `smc_e2e/parity/nautilus_v5_parity.py`, `reports/nautilus_v5_parity.json` |
| Deep reproducibility validation + Kaggle archive | **Done** (frozen pre-holdout E2E byte-identical to original; 61/61 `repro.py` checks PASS; Gatekeeper verify frozen run PASS; private dataset/notebook uploaded) | `smc_e2e/repro.py`, `tests/test_repro.py`, `reports/deep_validation_report.json`, `https://www.kaggle.com/datasets/opclown1/smc-v4-bybit-repro-20261227` |
| Per-month slice parameter/trade/model-weight artifacts + Kaggle notebook | **Done**: `export_slices` produces 36 monthly slices (10,730 B0 / 1,871 B1 trade rows, 36 LightGBM `model.txt` at 150 trees/58 features), per-slice `slice_params.csv/json` + trade CSVs + weight/feature-importance summaries, `lookahead_ok=true` (0 failed folds), and `walkforward_slices_kaggle.ipynb` | `smc_e2e/export_slices.py`, `reports/e2e/bybit_1m_monthly_v1/slices/`, `reports/e2e/bybit_1m_monthly_v1/walkforward_slices_kaggle.ipynb` |

## 1. 1m / Tick / MarkPrice data completion

### 1.1 Source facts (verified on this host)

- `GET https://api.bybit.com/v5/market/kline` (`category=linear`, `interval=1`,
  `limit<=1000`, `start`/`end` ms, returns `(start, end]` descending): history
  available from 2021-12-21; returned rows `[start_ms, open, high, low, close,
  volume, turnover]`. **Do not include forming bars**: require
  `timestamp + 60_000 <= now_ms`.
- `GET /v5/market/mark-price-kline` (`interval=1`, `limit<=1000`): history from
  2021-12-21, rows `[start_ms, open, high, low, close]`; included in full backfill
  (one vendor BNBUSDT 2022-05 high/open anomaly preserved raw; mark close is
  authoritative for funding/triggers).
- `GET /v5/market/funding/history` (`limit<=200`): 2021-12-20+ available;
  BTC/ETH/BNB currently 8h (`fundingInterval=480`). Do not hardcode 8h for
  future symbols; persist per-symbol interval.
- `GET /v5/market/recent-trade` (`limit<=1000`, no start/end): only the latest
  ~1000 trades (BTC ≈ 140 s). **Cannot backfill history** and current snapshots
  are inside the sealed holdout (`>= 2026-12-25T00:00:00Z`), so the research
  writer refuses them (`GovernanceViolation`).
- Historical tick archive:
  `https://public.bybit.com/trading/<SYM>/<SYM><YYYY-MM-DD>.csv.gz`
  (verified HEAD 200). gzip CSV header:
  `timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional`;
  `timestamp` is seconds float. Compressed day sizes observed/reported range
  ~31–165 MB per symbol-day → **multi-year 3-symbol tick archive is hundreds
  of GB to TB; not suitable for full CIFS backfill**.

### 1.2 Storage contract

Research staging (separate from governed lake; gitignored):

```
SMC_v4/data_staging/
  bybit_1m/<SYM>/1m/<SYM>_1m.parquet (+ .audit.json)
  bybit_mark/<SYM>/1m/<SYM>_mark_1m.parquet (+ .audit.json)        [pending]
  bybit_ticks/snapshots/<SYM>_recent_trades_<stamp>.parquet
  bybit_ticks/<SYM>/archive/<SYM>_<YYYY-MM-DD>_trades.parquet
  data-manifest.json                                                [pending]
```

- 1m OHLCV columns: `timestamp:int64` (bar open UTC ms, minute-aligned),
  `open/high/low/close/volume/quote_volume:float64`; strict increasing,
  duplicate-free, OHLC envelope valid, finite; `close_ms = timestamp + 60_000`.
- Tick columns: `exec_id:str, symbol:str, price:float64, size:float64,
  side:str, ts_ms:int64, [tick_direction, gross_value, home_notional,
  foreign_notional]`; unique `exec_id`, nonnegative size, positive price.
- Mark 1m columns: `timestamp, open, high, low, close` (no volume).
- Funding: keep real `ts_event`, `funding_interval_hours`, `funding_rate`;
  add optional `mark_price_at_settlement` aligned from 1m mark close.
- Global manifest: `schema_version, venue=BYBIT, product=LINEAR, symbols,
  generated_utc, holdout_cutoff_ms, files[{path, sha256, bytes, rows,
  first_ms, last_ms, interval, gaps, duplicates}], source_endpoints`.

### 1.3 Holdout separation

- Research staging and refreshes must never write bars/ticks/funding with
  timestamps at/after `2026-12-25T00:00:00Z` (enforced by
  `research_cutoff_ms()` in `smc_e2e/governance.py` and in `bybit_next.py`).
- Data at/after holdout start belongs to root-only
  `/opt/smc-governance/state/holdout_vault/` (mode `0700`, no research CLI
  writer; future collector must run under root/separate service).
- Before full backfill, split the current governed lake snapshot at
  `2026-12-25T00:00:00Z`; any research file whose `last_close_ms`/`last_ms`
  exceeds the cutoff is rejected by the Gatekeeper (`data_before_holdout`).

### 1.4 Current implementation evidence
#### Full backfill completed (2026-12-27)
- `backfill-data --start 2021-12-21 --end 2026-12-25 --workers 9 --part-workers 8`:
  - 1m OHLCV: 2,635,200 rows/symbol, 0 gaps/dups/OHLC violations; last close
    2026-12-25T00:00Z.
  - 1m mark: 2,635,200 rows/symbol, 0 gaps/dups; BNBUSDT 2022-05 has 1 vendor
    envelope anomaly (open 303.56 > high 303.50) preserved raw and recorded in
    audit.
  - Funding: 5,490 rows/symbol, 8h, 0 gaps/dups; identical to governed lake.
  - `data_staging/data-manifest.json`: 9 files (`1m:3, mark:3, funding:3`),
    `all_ok: true`, ~827 MB; `audit-data` PASS including 1m/mark entries.
#### Earlier sample evidence
- `smc_e2e fetch-1m --start 2026-12-20 --end 2026-12-24` (real Bybit API):
  - BTCUSDT: 5,760 rows, 2026-12-20 00:00 → 2026-12-24 00:00, gaps=0, ok.
  - ETHUSDT: 5,760 rows, gaps=0, ok.
  - BNBUSDT: 5,760 rows, gaps=0, ok.
  - Pagination fixed to account for Bybit `(start, end]` semantics; each page
    starts exactly at `cursor` without dropping the first bar.
- `fetch_1m_bars` now excludes forming bars, verifies requested coverage and
  fails closed (moves bad output to `.parquet.invalid` and raises if audit fails).
- Unit tests cover mock pagination, holdout refusal, tick snapshot guard, tick
  archive gzip fixture + holdout-day refusal.

### 1.5 Remaining tasks & acceptance

1. **Full 1m backfill (selected range or full 2021-12-21..2026-12-24)**:
   resumable monthly/daily parts; rate-limit handling for Bybit `retCode=10006`
   / HTTP 403 with exponential backoff+jitter; token bucket 5–8 req/s; avoid
   holding 2.6M rows in memory (per-day/month part then merge); audit must
   validate exact requested coverage and closed-bar cutoff. Acceptance:
   3 symbols × full research range, 0 duplicates/OHLC violations, documented
   gaps (if any) and global manifest sha256; research end ≤ holdout start.
2. **1m mark price backfill**: same pagination/audit; align funding settlement
   mark price at each `ts_event`; acceptance: 3 symbols coverage matches 1m
   OHLCV range; parity labels/simulator use mark price for funding (next step,
   not current 15m close proxy).
3. **Incremental funding sync**: by symbol, `funding/history` with `startTime`/
   `endTime` pagination 200/page; preserve per-symbol interval; no hardcoded 8h;
   gap detection at event level; acceptance: cover 15m range + holdout cutoff.
4. **Tick streaming collector (future forward / pilot windows only)**:
   Bybit public trade WebSocket for `BTCUSDT/ETHUSDT/BNBUSDT`; dedupe by
   `execId`, store UTC-ms partitioned gzip JSONL or parquet, checkpoints and
   reconnect; historical selective windows via public archive streaming (not
   full 5y); acceptance: replay fixture reconstructs trades for a UTC day and
   passes audit; no research writes ≥ holdout start.
5. **Integrate 1m into research**: add `1m` to `TF_MS`/`load_bars` (or explicit
   `load_1m_bars`), parameterize label/simulator/backtest resolution; default
   15m results remain unchanged until parity is accepted. Acceptance: 1m fill
   model config + tests; 15m backward compatibility.

## 2. NautilusTrader v2 Bybit parity

### 2.1 Environment (verified)

- Isolated env: `/home/da/.venvs/nautilus-v2` (Python 3.14.4,
  `nautilus_trader==2.0.0rc12`, plus pandas for reports).
- The rdagent conda env is Python 3.10.22 and cannot install v2
  (`requires_python <3.16,>=3.13`); do not touch it.
- v2 available APIs (verified): `nautilus_trader.backtest.BacktestEngine`,
  `BacktestNode`, `BacktestRunConfig`, `BacktestEngineConfig`;
  `nautilus_trader.trading.Strategy/StrategyConfig`;
  `nautilus_trader.execution.MakerTakerFeeModel/DefaultFillModel`;
  `nautilus_trader.adapters.bybit.{BybitDataClientConfig,BybitExecutionClientConfig,BybitDataClientFactory,BybitExecutionClientFactory}`.
- v2 `BacktestEngine.add_venue` expects:
  `venue=Venue("BYBIT"), oms_type=OmsType.NETTING, account_type=AccountType.MARGIN,
  starting_balances=[Money(100000, usdt)], base_currency=usdt, default_leverage=3.0,
  fee_model=MakerTakerFeeModel(0.0002, 0.00055), fill_model=DefaultFillModel()`.
  (Passing a `BacktestVenueConfig` object to `add_venue` fails in rc12; `run`
  takes nanosecond ints.)
- Instrument: `InstrumentId(Symbol("BTCUSDT-LINEAR"), Venue("BYBIT"))` →
  `BTCUSDT-LINEAR.BYBIT`, `CryptoPerpetual` with Bybit price/size precision
  from `smc_e2e/risk/engine.py`. Bar volume precision must equal instrument
  `size_precision`; Nautilus DefaultFillModel limits fills to a fraction of
  bar volume, so fixtures need enough volume or smaller qty.

### 2.2 Preflight result (done)

`reports/nautilus_v2_preflight.json` — PASS:
- version pinned `2.0.0rc12`;
- Bybit adapter configs/factories import; `BacktestNode`/`BacktestRunConfig`
  available;
- policy fees match engine (maker 0.0002 / taker 0.00055);
- policy universe matches BTC/ETH/BNB;
- for each symbol a deterministic fixture bar series executes:
  - LIMIT BUY @99.0 → filled as **MAKER** at 99.0; commission exactly
    `99 * qty * 0.0002`;
  - MARKET SELL reduce-only → filled as **TAKER**; commission exactly
    `exit_px * qty * 0.00055`;
  - orders filled, one position round trip.

Run:
```bash
/home/da/.venvs/nautilus-v2/bin/python SMC_v4/smc_e2e/parity/nautilus_v2_preflight.py \
  --out SMC_v4/reports/nautilus_v2_preflight.json
```

### 2.3 Full V5 parity fixtures (implemented, 10 fixtures + version pin = 11/11 checks PASS)

Fixtures (fixed UTC bars/ticks, research dates only `< 2026-12-25`; no holdout):

| ID | Scenario | Expected Nautilus v2 semantics | Pure-Python comparator |
|---|---|---|---|
| P1 | Entry limit t+1..t+3 | resting LIMIT reduce_only=false fills maker at limit, no same-bar entry | labels/simulator entry_ts/px/fee |
| P2 | TP1 1.5R limit 30% | reduce_only LIMIT SELL fills maker at TP1 (tick aligned) | legs[TP1] qty/px/fee/reason |
| P3 | TP2 2.0R market 70% | reduce_only MARKET fills taker; gap handling per fill model | legs[TP2] price/qty/fee |
| P4 | SL stop-market | reduce_only STOP_MARKET trigger, adverse gap fills at open (taker) | STOP_LOSS leg |
| P5 | TP1 fallback stop-market | after TP1 filled + beyond TP1, fallback trigger=TP1 for remaining 70%; adverse gap at open; original SL stays, no breakeven | TP1_FALLBACK leg |
| P6 | Same-bar conflicts | SL-first conservative pre-TP1; TP1 limit maker + TP2 market taker same bar; post-TP1 SL vs fallback ordering | labels/simulator same-bar rule |
| P7 | Partial fills / minQty | TP1 30% floor to size_increment; min_qty edge matches `split_exit_qty` | qty_tp1/qty_tp2 |
| P8 | Funding settlement | account balance adjustment at real funding ts_event with mark price, long pays positive; no double counting with labels | funding ledger |
| P9 | Bybit instrument mapping | `BTCUSDT-LINEAR.BYBIT`, price/size increments/min notional match `BYBIT_SPECS` | specs/payload compare |

Implemented in `smc_e2e/parity/nautilus_v5_parity.py`: 10 deterministic 1m
fixtures plus the Nautilus version-pin check (11/11 checks) run under the
pinned isolated v2 env and PASS against the Python 1m label reference
(fallback, fallback adverse gap, same-bar TP1+TP2,
TP1-then-original-SL, SL, SL gap, short TP1+TP2, entry expiry, minQty split,
funding settlement, version pin).  Checks compare fill price/quantity,
maker/taker commission, liquidity side, fill count, closed position and net
PnL including FundingRateUpdate; report `reports/nautilus_v5_parity.json`.
Production-scale `BacktestNode` + `ParquetDataCatalog` run is now implemented
for the 12h production proof window (`nautilus_prod_prep.py` +
`nautilus_prod_backtest.py`): real 1m/mark/funding + per-trade ticks + L2
top-20@1s depth snapshots, `bar_execution=False`, partial-fill V5 lifecycle,
managed L2 fallback guard, funding and shared risk engine.  Full-history
production backtests and larger L2 retention remain follow-up items; no
network keys are used.

### 2.4 Engine authority migration rule

- Until full parity passes, `smc_e2e/backtest/simulator.py` remains the
  research fast simulator; Nautilus v2 is the target authority for final
  acceptance/execution semantics.
- Do not extend the legacy `smc_e2e/execution/bybit.py` REST executor into a
  production state machine; production execution should use Nautilus Bybit
  adapter (testnet/demo first), while the Gatekeeper stays independent.
- 2.0.0rc12 is a release candidate: never use it with real funds.

## 3. Locked holdout

Policy: `/opt/smc-governance/policy/v1/holdout.json` (root-owned immutable).

- `holdout_id`: `H1_2026-12-25_2027-12-24`
- Half-open interval: **`[2026-12-25T00:00:00Z, 2027-12-25T00:00:00Z)`** —
  includes all of 2027-12-24.
- `max_evaluations`: 1; `unlock_required`: true; unlock file:
  `state/holdout_unlock.json` (root-owned, mode 0600/0444 non-writable; does
  not exist by default).
- **Why future-only**: historical 2021-12-21..2026-12-24 has already been used
  in prior walk-forward/experiments/audits (contaminated). Any historical
  holdout would not be clean. Therefore the only clean holdout is future data
  sealed at policy creation.

Enforcement (done):
- `smc_e2e/governance.py` reads holdout start from protected policy;
  `assert_research_window` rejects research windows reaching holdout;
  `prepare_panel` hard-trims research bars/funding at `close_ms <= cutoff`
  (`funding ts < cutoff`).
- `ExperimentSpec` `mode=research` must have all reason dates ≤ holdout start
  and `holdout_used=false`; `mode=holdout_evaluation` must have
  `holdout_used=true`, `holdout_id` match, `test_start >= holdout_start`,
  `test_end <= holdout_end`, and a valid root-owned unlock file matching
  policy hash + experiment id + unexpired + within evaluation budget.
- Gatekeeper `verify-run` checks config `walkforward.end` and folds
  `test_end_utc` ≤ holdout start, data audit `last_close_ms/last_ms` ≤ holdout
  start, and verifies data file sha256. In `holdout_evaluation` mode the
  research data-before-holdout check is skipped (otherwise holdout data could
  never be evaluated), but unlock + spec checks remain mandatory.
- Gatekeeper counts prior passing `holdout_evaluation` verify-run audit records
  against `max_evaluations`; `evaluations_used` in unlock is also honored.

Unlock procedure (operator only, not performed):
1. Stop research refreshes; root operator verifies candidate is frozen
   (config/model/data manifest hashes).
2. Root creates `/opt/smc-governance/state/holdout_unlock.json` with:
   `{"holdout_id":"H1_2026-12-25_2027-12-24","policy_hash":"<current>",
   "experiment_id":"<spec id>","approved_by":"<operator>",
   "approved_at":"<iso>","expires_at":"<iso>","evaluations_used":0}`,
   root-owned, mode 0444/0600 non-writable.
3. Run evaluation **once** with `--mode holdout_evaluation --spec ...`;
   Gatekeeper appends audit record; any rerun is rejected because prior
   audit count reaches max_evaluations=1.
4. Revoke unlock after evaluation; publish verdict + audit log hashes.

## 4. Protected directory and independent Gatekeeper

Location: **`/opt/smc-governance`** (local btrfs, outside CIFS workspace so
`chattr +i/+a` works; root-owned).

```
/opt/smc-governance/
  LOCK.json                 root 0444 +i  sha256/size for all protected files
  README.md                 root 0444 +i  protection model + threat model
  gatekeeper.py             root 0555 +i  standalone stdlib Gatekeeper
  policy/v1/ (dirs 0555)
    costs.json              root 0444 +i
    risk.json               root 0444 +i
    gates.json              root 0444 +i  (gates + gate_tuning + boundaries + wf constraints)
    universe.json           root 0444 +i  (universe + frozen strategy + data contract)
    holdout.json            root 0444 +i
  state/
    audit.jsonl             root 0666 +a  append-only decision log
    holdout_vault/          root 0700     reserved for >= holdout start data
    verdicts/               root 0755
```

- Agents (`da`) cannot write policy/LOCK/gatekeeper (0444/0555 + `chattr +i`)
  or truncate/delete audit log (`chattr +a`); verified with actual write
  attempts (`Operation not permitted`).
- Gatekeeper loads LOCK, verifies sha256/size for every protected file and
  root ownership/non-writable modes on every call; any mismatch fails closed.
- `ExperimentSpec` allowlist schema (`smc_e2e.experiment_spec.v1`): protected
  blocks may be omitted or must equal policy; `strategy_overrides` only
  `u_max`/`c_max` within boundaries; unknown keys rejected; config hash format
  checked; dates checked against holdout.
- `verify-run` checks:
  - required artifacts + manifest sha256/size (incl. `trades_b1.csv` when B1 enabled);
  - config canonical hash recomputed; protected `universe/costs/risk/gates/
    gate_tuning` exact match; frozen strategy fields exact match; no unknown
    strategy keys; `u_max/c_max` within policy boundaries; walkforward
    `label_max_hold_bars==0`, `step==test`, purge/embargo ≥4;
  - data audit ok/coverage, data file sha256, data before holdout (research);
  - folds test_end ≤ holdout, fold selected gate in policy grid;
  - independent metrics recomputed from `trades_*.csv` (pure stdlib) and
    compared with summary; required columns incl. `funding_complete`;
    funding_complete column must exist, be parseable, and all true;
  - independent gates (trades, net EV, PF, maxDD, stdlib 5-block bootstrap
    LCB, month-cluster LCB, Sharpe, positive fold ratio, funding) recomputed;
    summary B1 verdict pass and overall verdict must match independent result;
  - `B0_ONLY` when no B1; claimed PASS with failed checks rejected.
- Audit log records action/pass/failed_checks/policy hash/verdict sha256/mode/
  holdout_id/experiment_id.

### Residual risks (honest)

1. `da` is in the `sudo` group; a deliberately malicious agent invoking
   `sudo chattr -i` can still alter root files. Hard isolation requires
   removing sudo from the agent user / running Gatekeeper under a separate
   service user with a narrow API.
2. `state/audit.jsonl` is `0666 +a` so non-root Gatekeeper can append; another
   local user could append fake records (DoS nuisance; append-only prevents
   rewrite). Future: run Gatekeeper via root service and set logs 0600 +a.
3. Gatekeeper independently recomputes from `trades_*.csv`, not from raw
   market data re-simulation; full label/simulator/Nautilus recomputation and
   code-commit/model-hash verification are next-stage work.
4. `gate_tuning.selection_split=train` + 30-point grid remains a
   multiple-testing surface; monthly nested IS/OOS selection + DSR/PBO
   diagnostics are now reported (`selection_validation.json`) without changing
   protected Gate thresholds.  Remaining caveat: the three lookback windows
   overlap (weights additive), windows are not independent trials, and
   DSR/PBO are diagnostics rather than protected Gates; model-threshold
   selection still lacks a separate DSR correction.
5. Production Nautilus run uses a 12h full-depth L2 slice + 3 days of per-trade
   ticks (2024-04-01..04); full available L2 history is ~666GB compressed and
   exceeds current CIFS capacity.  Same-1m-bar SL/TP ordering is now resolved
   by real L2/trade events in the production harness; the fast 1m reference
   retains conservative SL-first.  Full-history Nautilus parity remains
   next-stage work.

## 5. Contract update / policy changes

Any legitimate policy change requires root:

1. `sudo chattr -i` on protected files being changed;
2. update policy/LOCK/re-seal;
3. record the change and reason in audit log/changelog;
4. rerun Gatekeeper info to obtain new `policy_hash`; existing ExperimentSpecs
   referencing the old hash will be rejected until regenerated.

## 6. Round-4 multi-agent findings integrated

- `arch-tutorial`: identified fallback adverse-gap bug (fixed this round),
  gate-tuning in-sample/DSR issue (documented pending), stale contract
  (replaced by governance policy v1), data/1m/Nautilus gaps.
- `audit-conv`: holdout contamination rationale, Nautilus rc12 version
  correction, sudo/immutable threat model (documented), DSR/PBO and fail-closed
  checklist.
- `scout-bybit`: Bybit API endpoints/limits/archive size estimates, holdout
  end-boundary bug (fixed), holdout_evaluation data check bug (fixed),
  max_evaluations enforcement (added audit counter), funding column
  fail-open (fixed), 1m forming-bar/coverage/fail-closed (fixed), V5 defects
  list.

Raw reports: `docs/agent_reports/round4_arch-tutorial.md`,
`round4_audit-conv.md`, `round4_scout-bybit.md`.

## 7. Monthly nested selection validation (DSR/PBO, 2026-12-27)

Implemented without modifying protected Gate/risk/cost/holdout policy:

- **Natural-month slices**: `test_months=1`, `step_months=1`, start
  `2022-04-01` so first monthly test 2024-01 has a full `T-730d` lookback from
  the 2021-12-21 data start; 36 contiguous OOS months 2024-01..2026-12 (last
  partial) with per-month gate selection and model retraining.
- **Lookback windows relative to test month start T** (2 recent days excluded):
  - window1 `[T-32d, T-2d)` weight 1.0 (~1 month);
  - window2 `[T-93d, T-33d)` weight 0.5 (~2 months);
  - window3 `[T-730d, T-2d)` weight 0.2 (~2 years; additive where overlapping
    with window1/2).  Any row with `ts >= T-2d` or
    `outcome_close_ms >= T-2d` is excluded; selection never touches the outer
    test month.
- **Half-month IS/OOS per window**: each calendar month inside a window is
  split into UTC day 1–15 IS (training/selection) and day 16–month-end OOS
  (nested validation only).  `u_max/c_max` selected on weighted IS rows using
  the protected 6×5 grid / `net_lcb` objective; min_trades=20; fallback reason
  recorded if no eligible gate.
- **DSR/PBO**: `smc_e2e/evaluation/overfitting.py` computes PSR, Deflated
  Sharpe Ratio (deflated for trial count) and PBO/CSCV on active trials (all-
  zero no-trade trials excluded; total trial count reported).  Reported per
  fold, aggregate nested OOS, and aggregate outer-test monthly trial matrices.
- **Monthly secondary validation**: `monthly_slices.csv` reports every
  natural-month slice for B0/B1: net PnL after fees/funding, win rate and max
  drawdown; `selection_validation.json` holds window counts/weights, nested
  metrics and DSR/PBO; `selection_trial_matrix.csv` and
  `selection_outer_trial_matrix.csv` hold trial matrices; `gate_tuning.csv`
  adds IS/OOS/nested columns.

Measured primary result `reports/e2e/bybit_1m_monthly_v1`:
Gatekeeper PASS; B0 10,730 trades / win 40.13% / net −99,944.64 / EV −9.31 /
PF 0.861 / maxDD 99.95%; B1 1,871 trades / win 41.37% / net −68,419.85 /
EV −36.57 / PF 0.905 / maxDD 80.24%; B1 REJECT (7 failed checks).  Monthly
slices: B0 5/36 positive months, B1 14/35 active positive.  Nested active-trial
DSR 0.0 (27/30 active) / PBO 0.0; outer-test active-trial DSR ≈0 (observed
Sharpe −0.018 vs benchmark 0.748; 24/30 active) / PBO 0.5714.  Honest
NO-GO/no-alpha conclusion unchanged.

## 8. Two-year L2 + trade-tick history and per-slice artifacts (2026-12-27)

- **Range and storage**: research window `[2024-12-01T00:00:00Z,
  2026-12-25T00:00:00Z)` (754 UTC days, 3 symbols, ends exactly at the sealed
  holdout start; 2026-12-24 is the last included day).  Complete raw
  `ob500`/`ob200` L2 zips are retained per symbol/day via `--l2-raw-only`
  (complete order-book archive bytes, sha256, structural snapshot check, no
  lossy resampling); daily per-trade ticks are stored as canonical sorted
  parquet with audits (0 duplicate exec IDs, nonmonotonic/price/size checks).
  The 2024-04-02 production slice additionally keeps parsed long-format delta
  parquet + top-20@1s depth snapshots for `BacktestNode`.
- **Why raw-only for 2 years**: the full 5-year L2 stream is hundreds of GB and
  parsed long-format delta parquet is much more CPU-expensive; raw ob500/ob200
  zips are the complete, storage-efficient source and can be converted to
  delta/depth parquet on demand by `backfill_l2_day`.  `audit-tick-l2` rebuilds
  the unified manifest across tick parquet, parsed L2 and raw L2 entries.
- **Per-slice exports** (`python -m smc_e2e.export_slices --run-dir <run>`):
  for all 36 natural-month slices (`2024-01..2026-12`) writes
  `slices/slice_params.csv` (gate `u_max/c_max`, model threshold and
  hyperparameters, nested selection stats, B0/B1 monthly metrics),
  `slices/fold_XX/trades_b0.csv` + `trades_b1.csv` (per-slice trade ledger),
  frozen `slices/fold_XX/model.txt` + `metadata.json` + `manifest.json` +
  `model_params.json` + feature importance, aggregate
  `model_weights_summary.csv` / `model_feature_importance.csv`, and
  `lookahead_audit.csv` (all slices PASS: `train_end <= val_start`,
  `val_end <= test_start`, recent-2-day exclusion verified).  A Kaggle-style
  notebook `walkforward_slices_kaggle.ipynb` documents loading the parameters,
  inspecting booster weights/feature gains and reconciling every slice's trade
  ledger.  No protected policy file was modified.
- **Measured 2-year backfill** (`reports/tick_l2_manifest.json`): 4,536 files,
  3,305,311,058 rows, 491,062,147,043 bytes, `all_ok=true`: 2,262 raw L2 files
  (2,262 = 754×3 days; 389,165,662,840 bytes; BTC 186.30 GB / ETH 177.02 GB /
  BNB 25.84 GB), 2,271 tick files (3,206,214,244 rows including 9 legacy
  2024-04 files; range 2024-12-01..2026-12-24 has 3,197,336,417 rows), and 3
  parsed production L2 files (99,096,814 rows).  BTCUSDT 2025-11-27 had two
  exact duplicate vendor trade rows dropped with audit counters
  (`raw_duplicate_exec_ids=2`, `duplicate_exec_ids_dropped=2`); all audits OK.
