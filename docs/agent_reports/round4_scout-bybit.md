# Round 4 — Bybit 1m/Tick、NautilusTrader v2 parity、locked holdout、protected Gatekeeper 审计与实施规格

- 审计方：`scout-bybit`（只读；**未修改 repo、`/opt/smc-governance` 或治理目录**，仅写本报告文件）。
- 审计快照（2026-12-26 ~16:00 UTC）：
  - 主线 `SMC_v4` branch `e2e-bybit`，HEAD **`67c773d`**（`feat(e2e): V5 exits + non-frozen u_max/c_max per-fold gate tuning`）。
  - **审计期间工作区出现并发未提交改动**（他人写入，非本审计）：`smc_e2e/governance.py`（新）、`smc_e2e/data/bybit_next.py`（新）、`smc_e2e/cli.py`、`smc_e2e/pipeline/e2e.py`、`smc_e2e/backtest/simulator.py`、`smc_e2e/labels/triple_barrier.py`、`tests/test_labels_simulator.py`、`tests/test_next_data_and_governance.py`（新）。下文以 `[工作区]` 标注未提交改动，其余为 `67c773d` 提交内容。
  - `SMC_v5` `/tmp/smc_v5_auto`，branch `automation/deterministic-research-loop`，HEAD **`299e13d`**。
  - 受保护治理目录已存在：`/opt/smc-governance`（root-owned，LOCK.json + policy/v1/*.json + gatekeeper.py + state）。
  - PDF 提取：`/tmp/e2e_scaling_law.txt`。

---

## 0. 结论摘要

1. **SMC_v4 主干已在 `67c773d` 完成上一轮要求的大部分**：V5 退出语义（TP1 30% limit maker / TP2 70% market taker / fallback / 无保本 / 原 SL）、非冻结 `u_max/c_max` 的 per-fold 训练窗网格选择、46 个测试（工作区加新测试共 51 个 test 函数）、新退出下已有实测报告（`reports/e2e/bybit_v1_v5`，2026-12-26，**B0/B1 均 REJECT**）。**不能再沿用 Round 3 报告中“配置还是 50%/保本/旧退出”的旧结论**。
2. **但“最新版”仍未完成本轮目标**：当前只有 15m OHLCV lake，1m/tick/mark 尚未接入主 E2E 与 NautilusTrader；`u_max/c_max` 目前是 per-fold 确定性网格选择（训练窗），不是 ML 学出的参数，且无 eligible 时静默回退默认值（fail-open）；训练/评估仅 15m bar，不能作为 NautilusTrader 权威语义。
3. **V5 automation 最新代码也不能盲抄**：`ml/labels.py` 的同 bar TP1+TP2 仍按 maker（`:10-14,183`）、funding 仍按 `entry_px × rate_sum`（未乘 TP1 后剩余 70%）且 `present >= expected` 存在边界 fail-open、`ml/gates.py:133-138` funding=None 默认 OK、`ml/evaluate.py:449-461` 训练异常回退 native SMC、`bench_recent.augment_rounds` 才叠加 funding（以 entry notional，不是剩余数量），`ml/scaling.py` 未把 cells 记入 `ml.ledger`。只能取它的结构（`params.py`、`0.constitution`、`windows_full/full_pack`、`ml/registry`、`ml/scaling` 的验证-only 纪律）。
4. **Bybit API 已实测确认 1m/mark/funding 可历史分页**：`/v5/market/kline interval=1` 上限 1000/页，2021-12-21 起可取；`/v5/market/mark-price-kline` 上限 1000/页，同样可取 2021-12-21 起；`/v5/market/funding/history` 上限 200/页，可查 2021-12；`/v5/market/recent-trade` 上限 1000 且**只能取最近约 2–3 分钟**（BTC 1000 条仅覆盖 140.6 秒），不能历史回填；历史逐笔走 `https://public.bybit.com/trading/<SYM>/<SYM><YYYY-MM-DD>.csv.gz`（已实测存在，BTC 日文件 31–165 MB 压缩）。
5. **NautilusTrader 2.0.0rc12 可用但当前 rdagent conda 环境不可安装**：PyPI `requires_python <3.16,>=3.13`（cp313/314/315 wheels），当前 rdagent 环境 Python 3.10.22 不兼容；系统 `/home/da/miniconda3/bin/python3` 是 3.14.10，可建独立 `nautilus-v2` venv。v2 提供 `BacktestNode`（`nautilus_trader.backtest`）、`nautilus_trader.config` 配置、`MakerTakerFeeModel`（`nautilus_trader.execution`）、`ParquetDataCatalog`（`nautilus_trader.persistence`）、`testkit.providers`（`TestDataProvider`/`TestInstrumentProvider`）；Bybit v2 公开导出 `BybitDataClientConfig`/`BybitExecutionClientConfig`/`BybitDataClientFactory`/`BybitExecutionClientFactory`/`BybitEnvironment` 等，**V5 live 使用的 1.221 名字 `BybitExecClientConfig`/`BybitLiveDataClientFactory`/`BybitLiveExecClientFactory` 在 v2 `__all__` 中已不在**，不能直接跑。
6. **locked holdout 已有策略但存在关键 bug**：`/opt/smc-governance/policy/v1/holdout.json` 定义 `H1_2026-12-25_2027-12-24`，但 `end` 写成 `2027-12-24T00:00:00Z`，按半开区间会漏掉 2027-12-24 全天；且 `gatekeeper.py` 的 `holdout_evaluation` 模式仍调用 `_verify_data_audit` 的 `data_before_holdout` 检查，**任何包含 holdout 数据的运行都会被判 `data_before_holdout` 失败**；`max_evaluations=1` 也没有被真正消费（`evaluations_used` 只读不增），可重复解锁。
7. **Gatekeeper 现有实现方向正确但 fail-closed 仍有漏洞**：`/opt/smc-governance/state/audit.jsonl` 是 `0666` 世界可写（虽有 `chattr +a`，任意本地用户可追加伪造记录），无 hash chain/签名；`_append_audit` 只检查 root owner；`_read_trades` 在缺数值时填 0、`_gate_checks` 只统计 `funding_complete is False`（缺列/空值会 fail-open）；Gatekeeper 只从 `trades_*.csv` 重算指标，未校验逐笔资金/费用/时间/fold/策略语义，也未校验代码 commit、模型 hash、标签/模拟器复现或 Nautilus parity；`METRIC_KEYS` 不含 bootstrap LCB，summary 里的 bootstrap 值未被比对；`manifest` 只校验已列文件、不要求 `trades_b1.csv`/model 文件，且 manifest 自身无签名/受保护副本。
8. **建议优先级**：先修持有/校验闭环（holdout end、holdout mode、一次性 unlock、audit log、Gatekeeper 逐笔/代码/模型校验与 1m/tick/mark 数据契约）→ 再补 1m + mark + funding 同步与数据 manifest → 再建 NautilusTrader 2.0.0rc12 独立环境与固定 parity fixture → 最后做 locked holdout 的前向采集/单次评估。不得在 holdout 上做任何研究/选参/特征/标签/阈值尝试。

---

## 1. 1m / Tick / MarkPrice / Funding 数据补齐（实施规格）

### 1.1 现状（直接读盘/实测）

- 治理湖 `/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/bybit_perpetuals`：
  - BTC/ETH/BNB 有 **15m / 30m / 1h / 4h**；15m 每标的 175,493 行，2021-12-21 19:30 → 2026-12-23 20:45 UTC（最后 close），0 缺口/重复；1h 43,843 行到 2026-12-22 15:00；4h 10,960 行到 2026-12-22 12:00。
  - **无 1m、无 TradeTick/QuoteTick、无 MarkPrice、无 L2**；`SMC_v4/smc_e2e/data/bybit.py:76-80` 的 `parquet_path` 明确拒绝 1m（`not in ("15m","30m","1h","4h")`）。
- Funding lake `/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/funding_rate_bybit`：BTC/ETH/BNB 各 5,490 行、2021-12-21 00:00 → **2026-12-24 16:00**、8h、0 缺口；当前（2026-12-26 ~16:00Z）缺 2026-12-25 00:00/08:00/16:00、2026-12-26 00:00/08:00（16:00 尚未到）。`SOLUSDT` 仅 1,410 行/2025-09-10 起（已从 E2E universe 删除）。
- **[工作区] 新模块** `smc_e2e/data/bybit_next.py` 已实现 1m REST 下载/审计、recent-trade 快照、Bybit public archive day loader（`fetch_1m_bars:121-247`、`audit_1m_bars:206-247`、`fetch_recent_trades:250-273`、`load_tick_archive_day:305-373`、`audit_ticks:376-408`）；但尚未接入 `data/bybit.py`/E2E pipeline，也不含 1m mark、funding 增量、全局 manifest、Nautilus catalog 导入。

### 1.2 Bybit API 实测（2026-12-26，只读）

| Endpoint | 实测上限/行为 | 历史可用性 | 返回结构 / 备注 |
|---|---|---:|---|
| `GET /v5/market/kline` (`interval=1`) | `limit=2000` 仍只回 **1000**；`start/end` 分页有效；返回按时间倒序 | BTC/ETH/BNB 2021-12-21 00:00 可查（实测 19:30 起对齐 1m 分钟网格）；2026-12-26 15:48 有最新（形成中）bar | `[start_ms, open, high, low, close, volume, turnover]`，字符串；需排除 `start_ms + 60_000 > now` 的 forming bar |
| `GET /v5/market/mark-price-kline` | `limit=2000` 仍只回 **1000**；`start/end` 可用 | BTC/ETH/BNB 2021-12-21 可查（实测 2021-12-21 00:00 起） | `[start_ms, open, high, low, close]`，无 volume；docs 称 futures `[1,1000]` |
| `GET /v5/market/funding/history` | `limit` 最大 **200**；只传 `startTime` 会报错；只传 `endTime`/都不传最多 200 条 | 实测 2021-12-20..2022-01-19 返回 91 条 8h 结算 | `fundingRate`, `fundingRateTimestamp`；当前 BTC/ETH/BNB 8h（instruments-info `fundingInterval=480`） |
| `GET /v5/market/recent-trade` | `limit` 最大 **1000**（spot 60/others 1000）；**无 start/end** | 只返回最近成交：BTC 1000 条覆盖约 **140.6 秒**；`start` 参数被忽略 | `execId, symbol, price, size, side, time, isBlockTrade, isRPITrade, seq`；**不能回填历史逐笔** |
| `https://public.bybit.com/trading/<SYM>/<SYM><YYYY-MM-DD>.csv.gz` | 实测存在（`BTCUSDT2024-01-01`、`2024-12-20`、`2026-12-23/24/25` HEAD 均 200）；URL 必须带 `YYYY-MM-DD` 连字符 | 历史逐笔归档（日文件） | gzip CSV header：`timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional`；`timestamp` 为秒级 float；文件很大（见下） |
| HTTP Limit | 官方 Rate Limit 页：IP **600 requests / 5s**；端点为 rolling seconds per UID（响应头 `X-Bapi-Limit*`）；返回 `retCode=10006` 或 403 需退避 | — | 当前 `bybit_next._default_transport` 只 retry 3 次、0.5/1.0s；需加 429/10006/403 退避、jitter、速率桶 |

### 1.3 规模估算（以 2021-12-21T19:30Z → 2026-12-26T15:48Z 计，共 **2,636,419 分钟**）

| 数据 | 每标行数 | 3 标总行数 | 1000/页请求数 | 8.33 req/s 纯 sleep/请求（0.12s） | 5 req/s 理论 | 压缩存储估算 |
|---|---:|---:|---:|---:|---:|---:|
| 1m OHLCV（3 标） | ~2,636,419 | ~7,909,257 | **7,910** | ~15.8 min（不含请求延迟，实际约 20–40 min） | ~26.4 min | 按现有 15m parquet 的 B/row 外推：BTC 146 MB、ETH 138 MB、BNB 104 MB，合计 **~388 MB**（`[INFERENCE]`，新 schema 无 datetime 列可能更小） |
| 1m MarkPrice（3 标） | ~2,636,419 | ~7,909,257 | 7,910 | ~15.8 min | ~26.4 min | 4 列无 volume，粗估 **~0.2–0.3 GB** |
| Funding（3 标，8h） | ~5,500/标 | ~16,500 | ~90（200/页） | <1 min | <1 min | <1 MB |
| Tick public archive（BTC 单日） | — | — | — | — | — | **30.9 MB**（2024-01-01）、**164.9 MB**（2024-12-20）、**103.6 MB**（2026-12-23）、**131.1 MB**（2026-12-24）、**105.6 MB**（2026-12-25）压缩；全 3 标 × 5 年将达数百 GB–TB 级，不能全量回填 |

> 说明：`bybit_next.fetch_1m_bars` 目前用 `sleep_s=0.12`（约 8.33 req/s）；若 API 端点实际限制低于此或出现 10006，应降到 5 req/s 并带指数退避。按官方 IP 600/5s（=120/s）不是瓶颈，但端点级 UID+IP 限制和突发 `10006` 必须处理。

### 1.4 推荐存储 schema / 布局 / 审计

**建议 staging root 与 research/holdout 物理分离**（当前 `bybit_next` 默认写到 repo 下 `SMC_v4/data_staging/bybit_1m|bybit_ticks`，需加入 `.gitignore` 或改到 `/home/da/iflow/database/03_governed_lake/...` 的下一版目录；不得把 holdout 数据写入 research root）：

```text
<research_staging>/bybit_1m/<SYM>/1m/<SYM>_1m.parquet
<research_staging>/bybit_mark/<SYM>/1m/<SYM>_mark_1m.parquet
<research_staging>/bybit_mark/<SYM>/15m/<SYM>_mark_15m.parquet   # 可选，用于 parity
<research_staging>/bybit_ticks/<SYM>/<YYYY-MM-DD>/<SYM>_<YYYY-MM-DD>_trades.parquet
<funding_root>/<SYM>/<SYM>_funding_rate.parquet                  # 已有 8h 格式
<research_staging>/data-manifest.json
```

字段契约：

- 1m OHLCV：`timestamp:int64`（UTC ms，bar open），`open/high/low/close/volume/quote_volume:float64`（`bybit_next._normalize_1m_rows` 已按此）；`close_ms = timestamp + 60_000`；按 `timestamp` 升序，不允许重复/非网格/空值；无需字符串 `datetime` 列（落盘时按需生成）。`source`/`schema_version` 写入 audit JSON，不塞进每行。
- mark 1m：`timestamp:int64, open/high/low/close:float64`；无 volume；hist 从 2021-12-21 可查；用 `close`（或结算时刻对应的 bar close）作为 funding/触发参考价。
- funding：`ts_event:int64, funding_interval_hours:int, funding_rate:float`；按 symbol 保存 interval（当前 BTC/ETH/BNB=8h，不得在代码里硬编码假设所有 future symbol 都是 8h）；可另存 `mark_price_at_settlement`（从 1m mark 按 `ts_event` 对齐）。
- ticks：`ts_ms:int64, symbol:str, price:float, size:float, side:str, exec_id:str, tick_direction:str, gross_value:float, home_notional:float, foreign_notional:float, seq:str|int`，按日期分区；archive 的 `timestamp` 秒级 float 转 ms（`bybit_next:346-347` 已做，但 `raw_bytes` 整日读入内存，需要 streaming）。
- 全局 manifest：`schema_version`, `venue=BYBIT`, `category=linear`, `generated_at_utc`, `files[{path,sha256,bytes,rows,first_ms,last_ms,interval,gaps,duplicates}]`, `holdout_cutoff_ms`, `symbols`, `source_endpoints`。

### 1.5 当前 `bybit_next.py` / V5 sync 需修的差距

`smc_e2e/data/bybit_next.py`（**[工作区]**）已有 holdout 切分、1m 基本校验、tick archive 基础，但需补：

1. **1m 未接入主数据层/pipeline**：`data/bybit.py:76-80` 仍拒绝 1m；`load_bars`/`audit_universe` 仅读 15m/1h/4h；需参数化 `TF_MS`/`parquet_path` 支持 1m（或单独 `load_1m_bars`），并让 `prepare_panel`/labels 可选 1m 路径，否则 1m 数据只是 staging 文件，不改变研究/回测结果。
2. **closed-bar 过滤**：`fetch_1m_bars` 只按 `start_ms <= timestamp < end_ms`，若调用方 `end_ms=now` 会收入 forming 1m bar；应在 fetch/audit 强制 `timestamp + 60_000 <= now_ms`，或要求调用方传 `end_ms <= latest_closed_start`（参考 V5 sync 的 `latest_closed_start` 逻辑）。
3. **fail-closed**：`fetch_1m_bars:202-203` 写完 parquet 后只返回 `audit_1m_bars`，即使 `rep["ok"] == False` 也不抛错；必须先校验再原子 replace，或写入 `.invalid` 并 raise；审计需验证 requested `[start,end)` 完整覆盖（当前仅用 `min(collected)`/`max(collected)` 作为 audit 范围，若 API 少返回开头/结尾不会失败）。
4. **速率/重试**：`_default_transport` 3 次 retry、0.5/1.0s，未处理 `retCode=10006`/HTTP 403 的 10 分钟 ban、未读 `X-Bapi-Limit*`；建议 token bucket 5–8 req/s + 指数退避 + 随机 jitter + 断点续传（按月/日 part 落盘，避免 2.6m 行全部驻留 dict）。
5. **mark/funding 未实现**：`bybit_next` 没有 `fetch_mark_1m`、`fetch_mark_15m`、`sync_funding_incremental`；需要新增（V5 `bybit_lab/automation/sync_bybit_ohlcv.py:377-424` 的 mark/funding 模式可借鉴，但它硬编码 15m、`SYMBOLS_DEFAULT` 含 `SOLUSDT`、默认 funding start 2022-12-21 与 `scripts/backfill_funding.py` 的 2021-12-21 不一致、README 的 2025-09-10 已过时）。
6. **全局 manifest/audit**：`fetch_1m_bars`/`load_tick_archive_day` 只写单文件 `.audit.json`，无跨标的 `data-manifest.json`；Gatekeeper 需要统一 snapshot hash、row range、coverage、schema version、source endpoint。
7. **tick 内存/网络**：`load_tick_archive_day:329-333` 用 `resp.read()` 把整日 gzip（实测 100–165 MB 压缩）全部读入内存再解压；改为流式下载 + `gzip.GzipFile` 逐行 + 按 chunk 写 parquet，支持断点/分片；不要试图全量下载 3 标 × 5 年。
8. **holdout 隔离**：`bybit_next` 对 research staging 正确拒绝 `>= 2026-12-25T00:00:00Z`，但 holdout 数据需要独立的 root-only `holdout_vault` 采集器（不能通过用户可调用的 research CLI 写）；1m/mark/funding holdout 可在结束后/期间采集到 vault；tick 可按日从 archive 下载到 vault（2026-12-25 文件已存在，105.6 MB 压缩）或用 WebSocket 实时采集。
9. **WebSocket 逐笔采集规格**（历史 archive 不可回填最近/未来逐笔时）：订阅 Bybit public linear trade channel（如 `publicTrade.BTCUSDT/ETHUSDT/BNBUSDT`），使用 `execId` 去重、按 UTC ms 落盘 gzip JSONL/Parquet 分区、保存 seq/连接状态和断点、重连后从上次最后 execId/ts 续采；仅作 Nautilus/TradeTick 验证与 holdout 前向采集，不在日常交易执行进程内。
10. **数据刷新**：当前 15m/1h/4h 和 funding 已陈旧于 2026-12-26，应先补 15m/30m/1h/4h + funding 到最新（并可同时补 1m/mark 到 2026-12-24 23:59 UTC 的 research segment），不要在 holdout 边界之后污染 research lake。

---

## 2. NautilusTrader 2.0.0rc12：Bybit Adapter / BacktestNode / Testkit 最小 parity fixture

### 2.1 可用性与版本事实（PyPI/docs 实测）

- PyPI `nautilus-trader`：最新稳定 `1.231.0`；**`2.0.0rc12` 已发布**（2026-12-26 06:04–06:13 UTC），`requires_python <3.16,>=3.13`；有 cp313/cp314/cp315 的 manylinux x86_64/aarch64、macOS arm64、win wheel（约 74–86 MB），也有 sdist（16.9 MB）。
- 本机环境：
  - `/home/da/miniconda3/envs/rdagent/bin/python` = **3.10.22，不能安装 2.0.0rc12**；当前 `import nautilus_trader` 为 False；`requirements.txt` 仍 pin `nautilus_trader==1.219.0`（历史 OKX repro）。
  - 系统 `/home/da/miniconda3/bin/python3` = **3.14.10**，满足 `>=3.13,<3.16`；应新建独立 venv（例如 `/home/da/miniconda3/envs/nautilus-v2` 或 `/home/da/.venv-nautilus-v2`，Python 3.14）安装 `nautilus_trader==2.0.0rc12`，**不要动 rdagent 环境**。
- v2 公开 API（来自 Nautilus 官方最新 docs）：
  - 高层回测：`from nautilus_trader.backtest import BacktestNode`；低层：`from nautilus_trader.backtest import BacktestEngine`。
  - 配置：`from nautilus_trader.config import BacktestDataConfig, BacktestEngineConfig, BacktestRunConfig, BacktestVenueConfig, DataCatalogConfig, LoggerConfig`；`from nautilus_trader.execution import MakerTakerFeeModel`；`from nautilus_trader.persistence import ParquetDataCatalog`。
  - 模型/数据：`from nautilus_trader.model import AccountType, BookType, Currency, OmsType, Quantity, NautilusDataType, ...`；`from nautilus_trader.core.datetime import dt_to_unix_nanos`。
  - Testkit：`from nautilus_trader.testkit.providers import TestDataProvider, TestInstrumentProvider`（文档示例）；Rust 侧 `nautilus_testkit` 提供 `ExecTester` 等执行测试工具（`crates/testkit/README.md`/exec testing spec）。`TestDataProvider` 在 wheel 安装时可能需联网下载示例数据，**CI/parity 应改用本地 `ParquetDataCatalog` fixture，不依赖网络**。
  - 官方文档 Bybit integration 在本地区访问被重定向为 "Unavailable in your region"，但 raw GitHub `develop/docs/integrations/bybit.md` 可读；Bybit 符号规范为 `BTCUSDT-LINEAR`（venue 后缀 `.BYBIT`，即 `BTCUSDT-LINEAR.BYBIT`），与 SMC_v4 一致。
  - v2 Bybit Python 导出（PyPI sdist `nautilus_trader/adapters/bybit/__init__.py`）：`BYBIT`, `BYBIT_CLIENT_ID`, `BYBIT_VENUE`, `BybitDataClientConfig`, `BybitDataClientFactory`, `BybitEnvironment`, `BybitExecutionClientConfig`, `BybitExecutionClientFactory`, `BybitProductType`, `BybitPositionIdx`, `BybitPositionMode`, `BybitTickerData` 等。文档示例：
    ```python
    BybitDataClientConfig(
        product_types=[BybitProductType.LINEAR],
        environment=BybitEnvironment.MAINNET,  # MAINNET / DEMO / TESTNET
        base_url_http="https://api.bybit.com",
        base_url_ws_public="wss://stream.bybit.com/v5/public/linear",
    )
    BybitExecutionClientConfig(
        product_types=[BybitProductType.LINEAR],
        environment=BybitEnvironment.DEMO,     # Demo 需 demo key
        api_key="...", api_secret="...",
        base_url_http="https://api-demo.bybit.com", ...
        load_ids=[...],  # 可选；仅限 BYBIT venue + 大写 symbol + 产品后缀
    )
    ```
    这些是 live/testnet/demo 配置；**不直接用于离线 BacktestNode**。V5 live `1.221` 的旧名字（`BybitExecClientConfig`, `BybitLiveDataClientFactory`, `BybitLiveExecClientFactory`）不在 v2 `__all__`，V5 live 的 1.221 monkey patch（demo zero balance/fee/coin-info 等）不应迁移到 v2；需基于 v2 重新实现策略/启动入口。
  - 官方 docs high-level 示例（已核对）：`BacktestVenueConfig(name="SIM", oms_type=OmsType.NETTING, account_type=AccountType.MARGIN, book_type=BookType.L1_MBP, base_currency=Currency.from_str("USD"), starting_balances=["1_000_000 USD"], fee_model=MakerTakerFeeModel(maker_rate=Decimal("0.00002"), taker_rate=Decimal("0.00002")))`；`BacktestDataConfig(data_type=NautilusDataType.QuoteTick, catalog=DataCatalogConfig(path=...), instrument_id=..., start_time=..., end_time=...)`；`BacktestRunConfig(venues=..., data=..., engine=BacktestEngineConfig(logging=LoggerConfig(stdout_level=LogLevel.ERROR)))`；`node = BacktestNode(configs=[config]); node.build(); node.add_builtin_strategy(...); node.run()`；自定义策略走 `ImportableStrategyConfig` / `node.add_strategy_from_config()`（具体名字需在 v2 venv 里再确认）。

### 2.2 最小 Bybit parity fixture 规格

1. **隔离环境**：Python 3.14 venv + `nautilus_trader==2.0.0rc12`（锁定 wheel hash），另装 pandas/pyarrow/numpy（版本与 rdagent 相同/兼容，pandas≥2.3.3, pyarrow≥25, numpy≥1.26.4 符合 v2 依赖）；不安装主网 key；`BYBIT_API_KEY/SECRET` 不设置，使用离线 catalog。
2. **fixture 数据**（写入临时 `ParquetDataCatalog`，再由 `BacktestDataConfig` 读取；生成物写入 run 的 `parity/` 并做 sha256）：
   - Instrument：BTCUSDT/ETHUSDT/BNBUSDT linear perpetual，venue `BYBIT`，instrument ID `BTCUSDT-LINEAR.BYBIT`，tickSize 0.10/0.01/0.01，qtyStep 0.001/0.01/0.01，minQty 同上，minNotional 5 USDT，maker 2.0 bps / taker 5.5 bps（`MakerTakerFeeModel(maker_rate=Decimal("0.0002"), taker_rate=Decimal("0.00055"))`）；构造 `CryptoPerpetual`（v2 `nautilus_trader.model` 文档存在；具体构造签名在 v2 venv 中确认）或从测试 instrument provider 加载并覆盖为 Bybit 规格。
   - Bars：1m OHLCV（时间戳 bar open，UTC）用于粗粒度 parity；同时准备合成 1m/QuoteTick/TradeTick 事件 fixture 以覆盖同 bar 内路径。
   - MarkPrice：`MarkPriceUpdate` 或 mark kline 1m；QuoteTick/TradeTick 用于触发价（若 v2 数据目录类型支持，需在 venv 验证 `NautilusDataType` 枚举名）。
   - Funding：`FundingSettlement`/资金费数据（v2 原生支持 backtest funding settlement；具体 catalog type 在 v2 venv 验证）；也可在策略中通过事件注入验证，但**不得与 Nautilus 原生 funding settlement 重复扣费**。
3. **BacktestVenueConfig**：`name="BYBIT"`（需与 instrument venue 一致；先跑 `TestInstrumentProvider` 最小例子验证 `BacktestVenueConfig` 的 name/venue 映射），`oms_type=NETTING`，`account_type=MARGIN`，`book_type=L1_MBP`，`starting_balances=["100000 USDT"]`，`fee_model=MakerTakerFeeModel(make=0.0002, take=0.00055)`；使用 `BacktestNode` + `ParquetDataCatalog`，不要用 `BacktestEngine` 手工 `add_bar` 重写撮合（v2 保留低层 API 但官方推荐 BacktestNode 作为语义权威）。
4. **策略（v2 原生订单，不能只在 `on_bar` 复刻退出）**：
   - 信号 bar close `t` 产出 limit entry（`close -/+ 0.20 * ATR14`），有效 `t+1..t+3`（无同 bar entry）；entry `LIMIT` GTC `reduce_only=False` maker。
   - 持仓后原生下单：TP1 `LIMIT` reduce_only、30% 数量、价格 1.5R（maker）；TP2 `MARKET` reduce_only、剩余 70%（taker）；SL `STOP_MARKET` reduce_only、原始 `max(1.5*ATR14,0.5%)`（trigger type 与 Bybit `triggerBy` 一致；SMC_v4 payload 默认 `MarkPrice`，fixture 必须明确 `triggerBy/TriggerType` 并用同一规则）；TP1 成交后若价格严格越过 TP1 且未触 TP2，再挂 reduce-only `STOP_MARKET` trigger=TP1（fallback，taker）；不移动 SL 到保本；TP1 限价未成交/部分成交时的撤单/剩余数量与 TP2/SL 竞争按策略/风控状态机处理。
   - 所有订单/成交/持仓/资金事件写入 `fills.csv`、`orders.csv`、`funding_settlements.csv`（字段：ts, order_id, client_order_id, instrument_id, side, type, qty, price, fee, maker, trigger, reason），与 SMC_v4 `trades_b0.csv` 对齐。
5. **最小测试矩阵**（每条都必须有断言与失败模式）：

| # | Fixture | 期望 |
|---|---|---|
| P1 | 信号 bar 0，limit 99.8；bar 0 触及限价但 bar1 才触及（或仅 bar0 触及） | 同 bar 不成交；t+1..t+3 内首次触及成交；maker fee 2.0 bps |
| P2 | bar1 成交，bar2 高点仅触及 TP1（1.5R） | 30% limit maker 成交；剩余 70% 继续持有；SL 仍为原 SL；无保本 |
| P3 | bar2 同 bar 触及 TP1 与 TP2 | TP1 30% maker + TP2 70% market taker（按 V5 用户语义，**不得复制 V5 同 bar TP2 maker 的旧行为**） |
| P4 | TP1 成交后 bar3 high > TP1 但 < TP2，bar4 回落 low <= TP1 | fallback 在 bar4 以 TP1 触发、taker 成交剩余 70%；若 bar4 开盘已跳空穿过 TP1，按 adverse gap/open 成交（与 SMC_v4 当前 `[工作区]` fallback gap 修复一致） |
| P5 | TP1 成交后 bar3 只触及 TP1 未严格越过，bar4 跌至原 SL | fallback 不触发；原 SL 以市价/taker 成交（无保本） |
| P6 | 同 bar SL 与 TP1/TP2/fallback 同时触及 | 保守 SL 优先；记录顺序与价格；验证空头对称 |
| P7 | 1m/QuoteTick 事件序列 + funding settlement（mark price） | 资金费在真实结算时刻按剩余数量/方向计入；不在 TP1 已平部分重复收费；不重复扣 Nautilus 原生 funding |
| P8 | 部分成交/拒单/撤单/断线重启/Bybit 无 OCO 的 TP1 限价撤销与 fallback/SL 数量同步 | 无超卖/反向开仓；reduce-only；状态机与 Nautilus cache/position 一致 |
| P9 | 2025-01 / 2026-09 或 holdout 之前的 1m/tick 窗口 | 与 SMC_v4 simulator/labels 逐 round outcome/exit_reason 一致；价格/数量/费用/资金在容差内（建议 price/qty 1e-8, fee 1e-9, net PnL 1e-3 USDT；先对合成 fixture 精确，再对真实窗口报告差异） |
| P10 | 1m vs 15m 对比 | 15m conservative SL-first 是下界近似；1m/QuoteTick 可解析 bar 内先后；差异必须记录，不能宣称 15m 等价 tick |

**Nautilus 权威边界**：SMC_v4 自建 15m simulator/labels 继续作为快速研究/CI 诊断，但 promotion 证据必须包含 v2 BacktestNode（1m + tick/quote 可用时）parity/validation 报告；V5 live 的 Nautilus 1.221 入口不是 v2，需单独迁移。

---

## 3. V5 automation 最新 vs SMC_v4 `smc_e2e` 差异与改造建议

| 主题 | SMC_v4 当前（`67c773d` + 工作区） | V5 `299e13d` 最新 | 建议 |
|---|---|---|---|
| 退出/geometry | `params.py`/`config.py`：TP1 30% limit maker、TP2 70% market taker、SL market、fallback A、无 BE、无 timeout；工作区已修 fallback gap open | `live` 一致；但 `simulator.py:359` 同 bar TP1+TP2 仍 `maker=True`，`ml/labels.py:10-14,183` 同 bar TP2 仍 maker；`params.py:49` 默认 `tp2_fill_mode="limit"`；`port_strategy.py:52` `HOLD_BARS=96`、labels 无 funding | 以 `SMC_v4` 新语义为准；不要复制 V5 labels/simulator 的 same-bar TP2 maker、96-bar timeout、无 funding；保留 `SMC_v4` 同 bar TP2 taker + fallback gap open |
| Funding | `SMC_v4` labels `[entry,exit)`、剩余数量 × bar close × rate；simulator `[entry,exit)` 剩余数量 × bar close；`funding_complete` 用 `actual>=expected` grid count | `ml/labels.py:228-238` `(entry,outcome]`、`entry_px * rate_sum`（始终 1.0 单位）、`present >= (outcome-entry)//8h`（网格边界可能漏计/ fail-open）；`SMCBacktester` 无 funding，`bench_recent.augment_rounds` 另用 `entry_px*qty_total` 在 `(entry,exit]` 叠加；`gates.py:133-138` funding=None 默认 OK；`dataset.py:80-83` 未过滤 `funding_complete` | 统一 funding 事件账本：窗口（建议 `[entry_close, exit_close)` 或明确 `(entry,exit]` 二选一）、真实结算价（mark price，缺则 bar close 并披露）、剩余数量（TP1 后 0.7）、long/short 符号、per-symbol interval、完整性以预期结算集合逐一覆盖（不得只比 count），缺失 fail-closed；labels/simulator/Nautilus 三处一致；V5 仅参考结构，不复制公式 |
| 非冻结 `u/c` | `gate_tuning.py` per-fold 训练窗网格；无 eligible 时 `gate_tuning.py:66,123` 返回 defaults (`0.30/0.30`) 并继续；candidate pool envelope 由 max grid 限定；`meta_label` 只预测 `P(win)` 阈值；`validate_config:332-359` `baseline_id=custom` 可跳过 geometry freeze | `port_strategy.py:462-523` 30d validation tail 选 `(u,c,min_score)`，`POOL_U_MAX=0.40/POOL_C_MAX=0.45/POOL_SCORE_MIN=50`；无解回退 `(0.30,0.30,60)`（同样 fail-open）；`0.constitution.md:8-18` 允许 `u_max,c_max,min_score`；`ml/scaling` 4 轴 ×3 seeds validation-only | 将候选池与 gate 解耦并冻结在“比网格宽”的上限；每 fold 只在 train+val 的内层因果窗选择（不要用 test/holdout）；无 eligible → ABSTAIN/INVALID，不得静默默认交易；所有 grid cells/trial 入 ledger；若要求 ML 直接更新 u/c，需要模型输出/校准阈值并版本化，当前确定性网格升级后可接 ML 选择；`baseline_id=custom` 不能绕过冻结几何（Gatekeeper 已拒绝，但 `validate_config` 也应拒绝） |
| Gates/指标 | `GateConfig`: min_oos_trades=100, PF≥1.2, maxDD≤20%, bootstrap net/month LCB>0, Sharpe≥0, positive_fold_ratio≥0.5, funding complete；`bootstrap_net_lcb` 是 5-trade block（不是 5-day）；`metrics.py:150-160` | `ml/gates.py`: min_oos_trades=40, 5-day block bootstrap EV LCB>0, PF>1.2, maxDD≤20%, Sharpe>0, all stages OOS EV>0, month clusters≥6, month cluster LCB>0, funding_costs_valid；`realism.py:94-126` 8h expected count 同样有边界瑕疵 | 选择一套版本化 Gate schema；建议 SMC_v4 增加 month cluster count、all-stage OOS EV、5-day block bootstrap（与 V5 对齐）及 funding coverage；把 bootstrap 算法、block 定义、随机种子、month 定义写进受保护 policy；不要按不同实现各算一套 |
| Windows/Holdout | `generate_folds` 18m/3m/3m step 3m from 2022-01-01..2026-12-24；最后 fold partial；无 locked holdout；当前工作区用 `/opt` policy 的 2026-12-25 cutoff 做 research trim | `windows.py` 5 weighted windows + VALIDATION + **2-day** HOLDOUT `[D-2,T]`；`stage_training.py --protocol sealed12m` / `realism.py:35-61` 有 12m sealed holdout（相对 D-365，并非固定 2026-12-25..2027-12-24）；`ml/windows_full.py` full pack 仍 2-day HOLDOUT | 保留 rolling 13 folds 作为 prequential 诊断；新增固定 locked holdout `[2026-12-25, 2027-12-24]`（见 §4），独立于 rolling；不要把 V5 2-day HOLDOUT 当 12m holdout；V5 sealed12m 逻辑也不能直接满足本次固定未来窗口 |
| Registry/Ledger | `models/registry.py` 简单 directory manifest（无 `manifest_hash`/required fields/size cap）；`pipeline/e2e.py:703-714` 写 `ledger.jsonl` 用 `try/except: pass` | `ml/registry.py` 有 required fields + `manifest_hash` + size cap + `verify`；`ml/ledger.py` SQLite WAL（runs/trials/decisions）；但 `e2e_cycle.py` scaling 未写 ledger | 采用 V5 registry 语义（manifest_hash、required fields、模型/feature/label/config hash、source commit、dataset sha256）；ledger 失败不能静默；scaling/holdout/ExperimentSpec all trials 入账 |
| 数据同步 | `data/bybit.py` 只读 15m/30m/1h/4h+funding；工作区 `bybit_next` 1m/tick 仅 staging | `bybit_lab/automation/sync_bybit_ohlcv.py`: 15m + optional mark 15m + funding，硬编码 `INTERVAL_MS=15m`，`SYMBOLS_DEFAULT` 含 SOLUSDT，funding 默认 2022-12-21/README 2025-09-10 与 backfill 2021-12-21 不一致 | 以 `SMC_v4` 3 标的为准；把 sync 参数化为 interval/bar_ms/closed-bar/retry/checkpoint，新增 1m/mark/funding 增量；修 V5 sync 的 SOL/stale defaults 仅在其 repo 独立处理，不在 SMC_v4 继承 |
| Nautilus live/backtest | self-built 15m simulator + execution seam；`requirements.txt` pin 1.219 | live 用 1.221 old Bybit adapter names + monkey patches；`bybit_lab/smc/nautilus_engine.py` 也基于 v1 API | Nautilus v2 独立环境 + BacktestNode/Testkit parity 为最终权威；SMC_v4 自建执行层退回研究/快速诊断；不在自建 `execution/bybit.py` 继续堆实盘状态机 |

**SMC_v4 其他具体未完成点**：
- `smc_e2e/config.py:332-359` `baseline_id: custom` 允许几何漂移，与“保留 v4/v5 几何、风控、执行冻结”冲突；应把冻结几何校验独立于 baseline（Gatekeeper policy 已有 `strategy_frozen` 但 config 自身仍应 fail-fast）。
- `smc_e2e/gate_tuning.py:66,123` 默认回退 `(u_max,c_max)` 并继续；应改为 `no_eligible → status=ABSTAIN/INVALID`，或显式预注册 fallback 且记录 trial count。
- `smc_e2e/gate_tuning.py:113-117` 每 fold 选 gate 仅存 `gate_tuning.csv`，未把全部 grid/trial 入 `ledger.jsonl`/SQLite；`models/meta_label.py` 只训练 `win` 二分类，未把 u/c 作为模型学习参数；若新需求要求 ML 更新 u/c，需新增模型输出/选择协议。
- `smc_e2e/pipeline/e2e.py:34-50` 仍是单进程 deterministic loop；`governance` 工作区已加 preflight/post-run hook，但 `ledger` 仍 try/except pass，`summary`/`model`/`code commit` 信息未完整纳入 Gatekeeper 校验。
- `smc_e2e/labels/triple_barrier.py:282-288` `funding_complete` 仅按事件数；`expected` 固定 `funding_interval_hours=8`；未使用 mark price；`apply_funding` 使用入场 bar close 价格；建议改成逐 settlement 事件账本（含 `ts_event, rate, mark_price, remaining_qty, direction, cost`）。
- `smc_e2e/backtest/simulator.py:272-276` funding 完整性只看事件数；`funding_complete` 在 `finalize` 计算但 `funding_events` 统计与 `_annotate_funding_complete` 重复；建议单一权威 funding ledger。
- `SMC_v4` 旧 OKX `strategy/`、`backtest/`、`v5/` 未清理；仍 pin `nautilus_trader==1.219`；需在文档/运行环境明确 legacy vs e2e；新 v2 环境用独立 requirements。
- 当前 `reports/e2e/bybit_v1_v5` 是**旧 15m 数据/当前 V5 退出/per-fold gate** 的实测，报告显示 B0/B1 均 REJECT；在 1m/tick/Nautilus/locked holdout 完成后必须重跑，不能拿旧数字证明新语义。

---

## 4. Locked holdout：2026-12-25..2027-12-24 规格与现有 policy 审计

### 4.1 时间边界（必须先统一）

- 用户窗口：**2026-12-25 00:00:00 UTC 至 2027-12-24 23:59:59.999 UTC**（覆盖 2026-12-25 至 2027-12-24 两个完整日历日边界）。
- 推荐存储为半开区间：`start = 2026-12-25T00:00:00Z`，`end = 2027-12-25T00:00:00Z`（`[start, end)`）。
- **当前 `/opt/smc-governance/policy/v1/holdout.json:5` 的 `end` 是 `2027-12-24T00:00:00Z`，按 `[start,end)` 会漏掉 2027-12-24 全天**；需要 root operator 更新 policy+LOCK（`policy/v1` 改 v2 或按流程重封）并在测试中加 `end` 断言：
  - `test_holdout_window_and_spec_guard` 目前只断言 `start == 2026-12-25T00:00:00Z`（`tests/test_next_data_and_governance.py:48`），未断言 end。
- 当前日期 2026-12-26，holdout 已经开始 1 天多；**现有 lake 只到 2026-12-23**，所以历史数据全部属于 research（但 2021-12-21..2026-12-24 已用于旧 walk-forward/审计，不能当“未来盲测”）；**只有 `[2026-12-25, 2027-12-25)` 的前向数据是干净 locked holdout**。gatekeeper policy 的 rationale 已正确写明这一点。

### 4.2 现有隔离链路（工作区）与缺陷

- 已有：
  - `smc_e2e/governance.py:80-95` `research_cutoff_ms` / `assert_research_window`；`pipeline/e2e.py:93-112` 在 `prepare_panel` 将 15m bars `close_ms <= cutoff`、funding `ts_event < cutoff` 截断；`run_baseline_backtest:321` 调 `assert_research_window`；`run_e2e:355` 写 spec 并 `verify_spec`，`:685` `verify_run`；工作区 `bybit_next` 在 research fetch 时拒绝 `>= cutoff`。
  - `/opt/smc-governance/state/holdout_vault` 已创建为 root-owned `0700`（当前空），`state/holdout_unlock.json` 不存在（符合未解锁状态）。
- 必须修的缺陷：
  1. **holdout end 差一天**（§4.1）。
  2. **holdout evaluation 的 Gatekeeper 自相矛盾**：`verify_run` 在 `mode=holdout_evaluation` 仍执行 `_verify_data_audit`（`gatekeeper.py:640-679`），其中 `last_close_ms > holdout_start` 即 `data_before_holdout` 失败；holdout 数据必然 `last_close_ms > start`，所以**holdout run 永远无法通过**。需要按 mode 分支：
     - research：要求全部数据 `close_ms <= holdout_start`（funding `ts_event < holdout_start`；当前 funding 检查用 `>` 应改 `>=`，`gatekeeper.py:675`；`spec_research_before_holdout` 也建议 `>=` 对 holdout start 禁止，数据 bar 的 close 等于 start 是边界 bar，需在 spec 中规定）。
     - holdout_evaluation：要求数据/窗口严格落在 `[holdout_start, holdout_end)`，且 `start/end` 与 policy 一致，验证 holdout data manifest hash；不得用 research `data_before_holdout` 条件。
  3. **一次性评估预算未消费**：`gatekeeper.py:204-233` `_unlock_check` 只读 `unlock["evaluations_used"] < max_evaluations`，不递增、不写审计回执、不拒绝第二次；必须由 root-owned 服务/文件原子地将 `evaluations_used` 从 0 改 1（或一次性 token 消费），并在受保护 verdict 保存 `holdout_access` 记录；重复调用应返回 `REJECT/ALREADY_USED`。
  4. **unlock 文件无签名/审批链**：只有 `_check_owner_and_mode` + `approved_by` 字符串；应要求 root 操作员签名/离线公钥验签、`policy_hash`、`experiment_id`、`holdout_id`、`expires_at`、`evaluations_used`，并验证 unlock 文件 hash 记录到 audit log。
  5. **一次性 unlock 的时间**：`_unlock_check` 目前只检查 `expires > now`，未检查 `now >= holdout_end`（评估只能在 2027-12-25T00:00Z 之后进行；否则应返回 `SEALED/NOT_DUE`），也未检查 `now >= holdout_start`；加时间窗校验。
  6. **holdout 数据采集**：`bybit_next` 拒绝 research 写 holdout；需要 root-only 采集器（1m kline、mark 1m、funding、按日 tick archive/WS）直接写 `state/holdout_vault`（root-only），保存每文件 SHA/coverage；2026-12-25 的 BTC tick archive 已存在（105.6 MB 压缩），1m/mark/funding 可通过 REST 回填；holdout 结束前不得生成 labels/features/回测/指标，不得在 research 盘读。
  7. **spec/verify 流程**：`governance.build_experiment_spec` 目前只构造 `mode=research`；需增加 holdout spec 模式（`holdout_used=true`, `holdout_id`, `test_start=2026-12-25...`, `test_end=2027-12-25...`, `data_start/end`）；`verify_spec` 对 research `bad_dates` 检查 `value > hs`（等号边界需按 bar/数据语义明确）；`holdout_evaluation` 要验证 `data_end <= end` 且 `test_end` 正确。

### 4.3 Holdout 生命周期/治理验收

- **封存前**：冻结候选：`code_commit`（git SHA + 可复现环境/容器 hash）、`config_hash`、`model hash`、`feature_schema_hash`、`label_schema_hash`、`gate_schema_hash`、`data_snapshot_id`、`holdout_id`、`policy_hash`；写入 root-owned `state/holdout_seal.json`，hash 入 audit。
- **研究期**：所有 research 数据/特征/标签/训练/选参/阈值/模型/实验 ledger 不得读取 `>= 2026-12-25T00:00Z` 的任何 bar/tick/funding/mark；`prepare_panel` 截断 + Gatekeeper `data_before_holdout` 双重 fail-closed；research CLI 的 1m/tick staging 拒绝 holdout。
- **评估期（2027-12-25 之后）**：root 创建一次性 unlock，绑定候选 manifest/policy hash；Gatekeeper 验证 spec、holdout data manifest、候选冻结 hash、`now >= end`、单次预算；评估输出只给 coarse release decision/blocker codes（按 V5 constitution C.3），不向研究循环返回 holdout trade list/阈值细节；无论 PASS/REJECT 都回写 protected verdict + audit；同一候选/窗口不得重试/调参。
- **测试**：新增 `end=2027-12-25T00:00Z` 边界测试、holdout mode 正向 fixture（用合成数据 + root-only unlock 模拟）、重复 unlock 拒绝、holdout 数据泄露拒绝、funding 恰好 `start` 拒绝、research spec `test_end == start` 政策明确、holdout 结束后一次评估记录。

---

## 5. Protected governance / 独立 Gatekeeper：现状审计、schema、CLI、审计日志、fail-closed 规则

### 5.1 `/opt/smc-governance` 现状（root-owned，已存在）

- 文件/权限：
  - `LOCK.json` 0444 root、`README.md` 0444、`policy/v1/{costs,risk,gates,holdout,universe}.json` 0444 root、`gatekeeper.py` 0555 root；`policy/` 0555；`state/` 0755；`state/holdout_vault` 0700 root；`state/verdicts` 0755（空）。
  - `lsattr`：`LOCK.json` / `gatekeeper.py` 为 `----i---`（immutable），`state/audit.jsonl` 为 `-----a--`（append-only）；但 `state/audit.jsonl` 权限是 **0666**（root:root，世界可写，见 `ls -l`），且 audit log 无 hash 链/签名。
  - 当前 `audit.jsonl` 已有 6+ 条 `verify-run`/`verify-spec` 记录（均 pass true；无 actor/run_dir/details 字段）。
- `gatekeeper.py` 能力：
  - `info`、`verify-spec`、`verify-run`（`gatekeeper.py:16-20,974-1020`）；每次 `verify` 通过 `_finish_verdict` 计算 `verdict_sha256` 并 append audit；退出码 0 PASS / 1 REJECT / 2 usage。
  - `load_policy`（`:126-163`）验证 LOCK 大小/SHA、root owner、文件 mode、路径不逃逸；加载 costs/risk/gates/holdout/universe。
  - `validate_spec`（`:247-349`）：白名单 keys、schema、policy version/hash、protected blocks 精确匹配、strategy_overrides allowlist/边界、config_hash 格式、trial_count、日期规则；research 禁止 `holdout_used`/date > holdout start；holdout mode 检查 holdout id/window/unlock。
  - `verify_run`（`:803-889`）：必需文件检查（config.json/summary.json/data_audit.json/manifest.json/folds.csv/trades_b0.csv）、config hash 重算（`_config_hash:792-800` 排除 data roots）、config 与 policy 校验、manifest 文件 hash 校验、data audit 文件 hash/覆盖/holdout 校验、research walkforward end/folds、b0/b1 metrics 从 trades_*.csv 重算、独立 gate 重算、verdict 一致性、overall verdict。
  - `_verify_config:720-765`：universe/costs/risk/gates/gate_tuning 与 policy 完全一致；`strategy_frozen` 全字段（含 EMA/ATR/vol/pullback/entry/SL/TP1/TP2/TP1 fraction/fallback/max_belief/min_score/pending）不能漂移；baseline_id 在 allowed；u/c 在边界；walkforward label_max_hold=0、step=test、purge>=4、embargo>=4。
  - `_verify_data_audit:640-679`：检查 audit ok、9 个 bar 文件/3 funding 文件存在、路径文件 sha256 重算、holdout 检查；`_verify_folds:767-789`：test_end <= holdout start、gate u/c 在 policy grid。
  - 当前 policy `gates.json:15-23`：`selection_split=train`；`u/c` grid `{0.20..0.45} × {0.15..0.35}`、min_trades=20、net_lcb；`allowed_baseline_ids` 含 custom；`costs.json` slippage 0；`holdout.json:5` end 差一天；`universe.json` `data_contract.required_timeframes` 只有 `15m,1h,4h`，`next_stage` 列了 1m/tick staging 路径但未纳入校验。
- 现有测试 `tests/test_next_data_and_governance.py`（**[工作区]**）5 个：gatekeeper info/protection、holdout spec 拒绝/ unlock 缺失、synthetic run 验证+tamper、1m guard/mock、tick snapshot/archive guard；覆盖了基本路径，但未覆盖下述 fail-open/边界 bug。

### 5.2 Gatekeeper 现状缺陷/风险（按严重度）

**P0（会导致错误放行或 holdout 不可用）**

1. **Holdout end 错一天**：`policy/v1/holdout.json:5` `end=2027-12-24T00:00:00Z`，实际应 `2027-12-25T00:00:00Z`（`[2026-12-25,2027-12-25)` 包含 2027-12-24 全天）；`tests/test_next_data_and_governance.py:48` 只断言 start。
2. **holdout evaluation 永远被 `data_before_holdout` 拒绝**：`gatekeeper.py:640-679` 在两种模式下都按 `last_close_ms > holdout_start` / `funding last_ms > holdout_start` 判错；holdout 数据必然晚于 start，因此无法通过；需要按 `mode` 区分 research/holdout，并对 holdout 验证 `[start,end)` 覆盖和 `holdout_vault` 数据 hash。
3. **一次性 unlock 未消费**：`_unlock_check:204-233` 只读 `evaluations_used`；无递增/写回/单次 token；重复 `verify-run --mode holdout_evaluation` 会反复通过；需要 root-owned 原子消费（或 root service）+ audit event + protected verdict；同时检查 `now >= holdout_end`，否则 `SEALED/not_due`。
4. **trades CSV 行级/会计/funding fail-open**：
   - `_read_trades:363-397` 缺数值填 0（`:372-379`），`funding_complete` 缺失时不设置字段，`:569-572` 只统计 `is False` → 缺列/空值被当“0 incomplete”通过；应对缺失列/未知值 `None`/NaN 直接 fail，要求每行 `funding_complete is True`。
   - `_verify_arm:598-637` 只重算聚合指标，不校验每行 `net_pnl == gross_pnl - fees - funding`、`win == (net_pnl > 0)`、fee=maker/taker 费率、价格/qty 对齐、exit_reason 合法、timestamps/fold 属于测试窗、purge/maturity、无未来数据；伪造一组自洽 CSV 即可通过聚合。
   - Gatekeeper 不校验 `trades_*.csv` 的 header/必填列/空表/重复行；`METRIC_KEYS:591-595` 不含 `bootstrap_net_lcb`/`bootstrap_month_lcb`/`net_expectancy_lcb`，summary 中 bootstrap 值未被比对；Gatekeeper 的 `_bootstrap_lcb` 使用 Python `random.Random`，与 `smc_e2e/backtest/metrics.py:37-64` 的 numpy `default_rng` 不同；`_month_lcb` 使用 `exit_ts//30d` 而 V5 用 calendar month；需统一算法/种子/定义并比较。
5. **无代码/模型/标签/模拟器级防篡改**：Gatekeeper 只看 `config.json` 的冻结字段 + `trades_*.csv` 聚合；`experiment_spec` 允许 `code_commit` 但 `governance.build_experiment_spec` 未写入，`config.json` 无 git SHA/code hash，Gatekeeper 不验证 `labels/triple_barrier.py`/`simulator.py`/`features` 代码版本，也不重放 canonical label/simulator；研究进程可改策略代码仍通过 config 检查。需固定 code_commit + 可复现环境 hash，Gatekeeper 用受保护/固定镜像 code 对样本/全量 replay 或校验 canonical 标签/交易生成逻辑；模型文件 hash/manifest 与训练窗口/特征 schema 纳入校验。
6. **审计日志完整性问题**：`state/audit.jsonl` mode **0666**（即便 `chattr +a` 阻止 truncate，任何本地用户仍可追加 fake 行），无 `prev_hash/event_hash`、无签名、无 actor/run_dir/artifact/data manifest hash；`state/verdicts` 为空，verdict 写在用户可写的 `run_dir`（`pipeline/e2e.py:685`）；`_append_audit:926-947` 只检查 uid root、不检查 mode/immutable attr；错误路径（`_error_verdict`）不写审计；`README` 自述 `da` 在 sudo 组，真正隔离需移除 sudo/root service。当前仅为“root immutable 文件 + 用户流程 tamper-evident”，不是对恶意 root 的边界。
7. **research 与 holdout 的 funding 边界不一致**：`_verify_data_audit:675` 用 `last_ms > holdout_start`（等于 start 的 funding 会被放行）；`holdout.json` 说 “at or after holdout.start” 不得读；应改 `>=`，同时 spec 日期规则统一（`spec_research_before_holdout` 现在 `bad_dates if v > hs`，`test_end == hs` 对 bar close 可取但 funding 不可；按数据语义写清）。

**P1（证据链/协议缺口）**

8. **Gatekeeper 只覆盖当前 15m/1h/4h data contract**：`policy/v1/universe.json` `required_timeframes=["15m","1h","4h"]`，无 1m/mark/tick/funding settlement 覆盖检查；不检查数据文件覆盖 `walkforward.start/test_end`（只检查最后时间不超过 holdout start）；不检查数据 freshness/缺口/off-grid/duplicates（依赖 `data_audit.json` 自报，但只比 SHA 和 ok；可被自洽伪造）；需由 Gatekeeper 直接读取 parquet/audit schema 或重算核心不变量，且对 1m/mark/tick 加 contract hash。
9. **`verify-run` 未强制 `scan` spec 与 artifact 完整集**：`spec_path` optional；research mode 不传 spec 也能通过；`required_files` 仅 6 个，不要求 `trades_b1.csv`（若有 b1）、`gate_tuning.csv`、`panel_manifest.json`、`factor_ic.csv`、模型/registry 文件、`ledger.jsonl`；`_verify_manifest` 只校验 manifest 里列出的文件，不校验 manifest 自签/完整性；`manifest.json` 本身无签名；`governance_verdict.json` 不在 manifest 内。需 manifest 自签/外部 root 记录 + 必填文件列表 + 模型/数据/代码 hash。
10. **Folds/gate tuning 校验不足**：`_verify_folds` 只检查 `test_end <= holdout` 和 gate 在 grid；不检查 `folds.csv` 与 `summary.folds` 一致性、train/val/test 边界/purge/embargo/maturity、fold 数量、test 连续覆盖、`gate_tuning.csv` 全 grid/trial 数与 ledger、`selection_split=train` 是否允许、OOS 是否被用于选 gate/阈值；当前 policy 把 `selection_split=train` 锁定，需方法评审（建议 `validation`/inner causal CV，或明确 pre-register train selection 并计入 multiple-testing）。
11. **Policy 与实现漂移**：`validate_config` 对 `baseline_id=custom` 跳过 geometry freeze（`config.py:340-359`），而 Gatekeeper `_verify_config` 始终校验 `strategy_frozen`；`tests/test_config.py:88-93` 还断言 custom 可改 `tp1_fraction=0.50`，与冻结需求冲突；需统一：config 端无论 baseline 都拒绝冻结字段漂移（custom 只能改 allowlist u/c 或单独版本）。
12. **Policy 成本/门禁口径**：`costs.json` `taker_slippage_bps=0.0`（无 0/2/5 敏感性运行）；`gates.json` 未包含 month cluster count≥6/all-stage EV（与 V5 最新 gates 不同）、`min_oos_trades=100` 与 V5 40 不同；需冻结一套 schema 并版本化；`allowed_baseline_ids` 含 custom，Gatekeeper 虽仍查 frozen，但应明确 custom 的 allowlist。
13. **Pipeline 侧 fail-open**：`pipeline/e2e.py:703-714` ledger append `try/except pass`；`run_e2e` 在 `verify_run` 失败时已写 run 文件但不写 rejected ledger/受保护拒绝记录；`governance.py:36-37` 硬编码 `/opt/smc-governance`，`policy_info` `lru_cache(maxsize=1)` 在长进程中可能缓存旧 policy；需 pin policy_hash 于 run 开始/结束校验并清理缓存；`prepare_panel` 在未装 gatekeeper 的 env 会 fail（当前本地测试依赖 `/opt` 存在，CI 需明确）；`data/bybit.py` 的 `audit_universe` 与 `bybit_next` staging 分离。

### 5.3 Gatekeeper 必须校验的文件与指标清单

**必须校验/纳入 manifest 的文件**（缺一即 `INVALID/REJECT`）：

- 治理侧：`policy/v1/{gates,risk,costs,holdout,universe}.json`、`LOCK.json`、`gatekeeper.py`、`state/holdout_unlock.json`（仅 holdout mode）、`state/holdout_seal.json`、`state/audit.jsonl`（链完整性）、数据 manifest/holdout vault manifest。
- Run 侧：`experiment_spec.json`（含 code_commit/config_hash/dataset id/trial_count）、`config.json`、`data_audit.json`、`panel_manifest.json`、`folds.csv`、`gate_tuning.csv`、`summary.json`、`trades_b0.csv`、`trades_b1.csv`（若 b1）、`factor_ic.csv`、`report.md`、`manifest.json`、registry 下各 fold `manifest.json`/`model.txt`/`metadata.json`、`ledger.jsonl`、`governance_verdict.json`；Nautilus parity（后续）：`parity_summary.json`、`orders.csv`、`fills.csv`、`funding_settlements.csv`、`legs.csv`、catalog/instrument manifest；所有文件 SHA-256、size、schema/row count。
- Holdout 数据：1m OHLCV、mark 1m、funding 8h、tick archive/WS 分区、`holdout_vault_manifest.json`（start/end/coverage/gaps/duplicates/sha/source/collected_by），仅 root 可写。

**必须校验/独立重算的指标与不变量**：

- 行级：`trades` 行数/唯一 trade/fold ID、`gross_pnl/fees/funding/net_pnl` 恒等式、`win == net_pnl>0`、fee 费率（entry/TP1 maker 2.0 bps；TP2/SL/fallback taker 5.5 bps + slippage）、qty step/minQty/minNotional、entry/exit 时间在 fold/test 内、`exit_ts >= entry_ts`、无 NaN/负 qty、`funding_complete` 全 True、exit_reason 枚举（STOP_LOSS/TP1/TP2/TP1_FALLBACK/TP1_TP2/END_OF_WINDOW/TIMEOUT）、`legs` 30/70 与 `split_exit_qty` 一致。
- 聚合：trades/wins/win_rate、gross_pnl/fees/funding/net_pnl、net_expectancy、PF、max_drawdown(_pct)、Sharpe/Calmar、avg_R、bootstrap_net_lcb（5-day block / 定义固定）、bootstrap_month_lcb（calendar month）、month_clusters≥6、positive_fold_ratio、funding_incomplete=0、all-stage OOS EV>0（若采用 V5 schema）、slippage 0/2/5 敏感性报告；summary 与独立重算逐项在固定容差（如 1e-4/1e-6 相对）内一致。
- Gate：`min_oos_trades`、net EV>0 且 net PnL>0、PF≥1.2、maxDD≤20%、bootstrap LCB>0、month LCB>0、Sharpe≥0/>0、positive fold ratio、funding coverage、选择/验证/测试隔离、holdout 边界、OOS 未进入选择、ExperimentSpec trial_count/ledger 核对。
- 数据/模型：文件 SHA 与 sealed manifest 一致、数据覆盖窗口/无缺口/无未来泄漏、feature schema hash、label schema hash、gate schema hash、model hash、git commit/环境 hash、Nautilus parity 通过/容差、registry manifest_hash 验证、无未授权 live 订单/密钥（demo/dry-run guard）。
- Gatekeeper 不能盲信 `summary.json`/`trades_*.csv` 自报；至少独立重算上述行级/聚合/账本指标；理想上由 Gatekeeper 使用受保护代码/容器对 `data_audit` 与交易生成做 canonical replay（或对每 fold 绝对 sample + 全量抽样）。

### 5.4 建议的 schema / CLI / audit log / fail-closed 规则

**Schema（示例）**

```json
// ExperimentSpec (必须包含；unknown keys 拒绝)
{
  "schema": "smc_e2e.experiment_spec.v2",
  "experiment_id": "smc_v4_bybit:...",
  "mode": "research",
  "code_commit": "67c773d...",
  "code_tree_sha256": "...",
  "config_hash": "...",
  "config_path": "...",
  "data_snapshot_id": "...",
  "data_manifest_sha256": "...",
  "data_start": "2021-12-21T00:00:00Z",
  "data_end": "2026-12-25T00:00:00Z",
  "train_start": "...", "train_end": "...",
  "val_start": "...", "val_end": "...",
  "test_start": "...", "test_end": "...",
  "holdout_used": false,
  "holdout_id": "H1_2026-12-25_2027-12-24",
  "protected_policy_version": "v2",
  "protected_policy_hash": "...",
  "costs": {"maker_fee_rate": 0.0002, "taker_fee_rate": 0.00055, "taker_slippage_bps": 0.0, "include_funding": true, "funding_interval_hours": 8},
  "risk": {"risk_pct": 0.01, "pool_margin": 0.9, "leverage": 3.0, "max_concurrent_positions": 3, "max_loss_streak": 3, "cooldown_bars": 48, "initial_equity": 100000.0},
  "gates": {"min_oos_trades": 100, "min_net_expectancy": 0.0, "min_profit_factor": 1.2, "max_drawdown_pct": 0.2, "min_bootstrap_lcb": 0.0, "min_month_cluster_lcb": 0.0, "min_positive_fold_ratio": 0.5, "min_sharpe": 0.0, "require_positive_net": true, "require_funding_coverage": true},
  "gate_tuning": {"enabled": true, "selection_split": "validation", "u_max_grid": [0.2,0.25,0.3,0.35,0.4,0.45], "c_max_grid": [0.15,0.2,0.25,0.3,0.35], "min_trades": 20, "objective": "net_lcb", "lcb_z": 1.96},
  "strategy_overrides": {"u_max": 0.30, "c_max": 0.30},
  "model": {"enabled": true, "type": "lightgbm_meta_label", "seed": 0},
  "trial_count": 390,
  "artifacts": {"run_dir": "..."}
}
```

- **Verdict schema**：`schema`, `action`, `status` (`PASS|REJECT|ABSTAIN|INVALID|SEALED`), `pass`, `failed_checks`, `checks`, `details`, `policy_version/hash`, `spec_sha256`, `config_hash`, `code_commit`, `data_snapshot_id`, `run_manifest_sha256`, `generated_utc`, `verdict_sha256`；root 保存到 `state/verdicts/<run_id>/<verdict>.json`（0444），同时 append audit。
- **Audit log schema**：每行 `event_id`, `prev_hash`, `event_hash`（对 canonical event 字段）、`ts_utc`, `actor`（root/服务账号/人类审批 ID）、`role`（researcher/gatekeeper/operator/rdagent）、`action`（data_snapshot/run_submit/spec_verify/run_verify/decision/holdout_unlock/holdout_access/registry_publish/approve）、`experiment_id`, `run_id`, `artifact_sha256`, `policy_hash`, `code_commit`, `data_snapshot_id`, `decision`, `reason_codes`, `details`；启动时校验链连续、文件 root-owned、非 world-writable、immutable/append-only；任何 error/denial 也写事件（best-effort 不能 silent pass；无法写审计必须 fail-closed）。
- **CLI（建议扩展现有 3 个命令）**：
  - `gatekeeper info`
  - `verify-spec --spec PATH [--mode research|holdout_evaluation]`
  - `verify-run --run-dir DIR --spec PATH --mode research|holdout_evaluation --out PATH`
  - `verify-data --manifest PATH [--include 1m,mark,tick,funding]`
  - `verify-parity --parity-dir DIR [--tolerance ...]`
  - `holdout seal --candidate MANIFEST`（root only）；`holdout unlock --experiment-id ... --expires-at ...`（root only，写入 root-owned unlock，签名）；`holdout evaluate --spec ...`（检查 `now >= end`、消费一次 budget、写入 protected verdict）；`audit verify`；`registry approve`（人工审批）；退出码：`0 PASS`，`1 REJECT`，`2 USAGE/ERROR`，`3 INVALID/UNVERIFIABLE`，`4 SEALED/NOT_DUE/ALREADY_USED`；所有调用都要 append audit 并保留 root verdict。
- **Fail-closed 规则（必须实现）**：
  - 缺失/不可读/乱码/空/NaN/未知枚举/缺列/重复/路径逃逸/非 root 写入/权限过宽/哈希不匹配 → `INVALID/REJECT`，不得默认 0/OK；
  - `ExperimentSpec` 超出 allowlist、修改 Gate/Risk/Costs/Holdout/Universe/Frozen geometry、research 访问 holdout、holdout 多次/过期/未到 end、holdout 数据不在 vault/hash 不符 → `REJECT`；
  - 训练/模型异常/无验证样本/无合格 gate → `ABSTAIN/INVALID`，**不得回退 native SMC / 默认参数**（修 `gate_tuning` 默认回退与 V5 `evaluate` 的 `native_gate_fallback`）；
  - Gatekeeper 只读受保护 policy；不可由 research/RDAgent/LLM 修改；无人工批准不得 activate/部署；不自动交易；`E2E_ALLOW_BYBIT_LIVE`/demo guard 继续保留。

---

## 6. 可执行实施顺序（建议）

**P0（先修治理/边界，保证不出错）**

1. 由 root operator（不是本审计）更新 holdout policy：`end=2027-12-25T00:00:00Z`（或明确 inclusive 定义），更新 `holdout_id`/LOCK；补 `tests/test_next_data_and_governance.py` 的 end 边界测试。
2. 修 Gatekeeper：
   - `_verify_data_audit` 按 research/holdout 模式分支；research `funding last_ms >= holdout_start` 拒绝；holdout 验证 `[start,end)` 数据与 vault hash；
   - 消费一次性 unlock（原子写/受保护服务），检查 `now >= end`，重复评估拒绝；
   - `_read_trades`/`_verify_arm` 增加必填列、行级会计/时间/fold/funding 校验，缺列/空值 fail-closed；`funding_complete` 必须全 True；
   - 对比 summary 中 bootstrap metrics（统一 RNG/5-day block/calendar month 定义）并纳入 `METRIC_KEYS`；
   - 要求 spec + 完整 artifact 列表；manifest 自签/root verdict 副本；代码 commit/模型 hash/数据 manifest hash；禁止 `baseline_id=custom` 绕过冻结几何（config 端同步修）；
   - 修 `state/audit.jsonl` 权限/root 保护 + hash chain + actor/run/artifact 字段；`state/verdicts` 保存 root 副本；移除 `da` 的 sudo/改用独立 gatekeeper 用户或 root service（按可行性）。
3. 1m/mark/funding 数据补齐：修正 `bybit_next` closed-bar、fail-on-audit、retry/checkpoint、全局 manifest；新增 mark 1m/15m + funding 增量；先将 research 数据刷新到 `2026-12-24 23:59 UTC`（15m/30m/1h/4h+1m+mark+funding），holdout 数据通过 root vault collector 从 `2026-12-25` 起采集（1m/mark/funding REST 可回填，tick archive 按日/WS；2026-12-25 BTC 压缩约 105MB，禁止全量 5 年三标的盲目下载）。
4. 建独立 `nautilus-v2` Python 3.14 venv 安装 `nautilus_trader==2.0.0rc12`（验证 import/BacktestNode/Testkit 实际 API），先不迁移 V5 live，只做离线 fixture。

**P1（Nautilus parity / 证据链）**

5. 实现 §2.2 最小 parity fixture：Bybit instrument + `BacktestNode` + `MakerTakerFeeModel` + native entry/TP1/TP2/SL/fallback + funding settlement；先合成 fixture P1–P8，再 1m/QuoteTick/TradeTick 真实窗口 P9；输出 parity manifest/hash，接入 Gatekeeper `verify-parity`。
6. 统一 labels/simulator/Nautilus 的 funding 事件账本、mark price、gap/slippage 与 30/70 小仓 split；修 `gate_tuning` 无解回退、`selection_split` 方法论、V5 reference fail-open 不复制；补 0/2/5 bps 敏感性。
7. Gatekeeper 增加 canonical code/数据 replay（至少抽样/固定 fixture）及 model/feature/label/schema hashes；把 `ledger.jsonl` 改为 fail-closed SQLite/JSONL with hash chain；所有 trial 入账；Scaling Law 采用 V5 `ml/scaling.py` 的 4 轴×3 seeds、validation-only、loss 幂律只作诊断、真实 OOS/净 EV/Sharpe 曲线，且不把 HOLDOUT 纳入 sweep（参见 `/tmp/smc_v5_auto/ml/scaling.py:51-67,222,399`；需补 ledger 记录）。

**P2（locked holdout 与发布）**

8. 预注册并封存候选（代码/模型/配置/数据 snapshot hash）；2027-12-25 前不评估；使用 root-only holdout vault 与一次性解锁；评估只输出 coarse decision；任何失败保留旧 Champion，人工批准后才能 demo/实盘；新增 `holdout_eval` 报告与 Gatekeeper 拒绝记录。
9. 清理/隔离 legacy OKX code 与 1.219 requirement；更新 `docs/E2E_ARCHITECTURE.md`/`E2E_BYBIT_RUNBOOK.md`：目前仍写 “no 1m/tick/holdout/Gatekeeper”，与工作区新代码不一致。

---

## 7. 只读验证记录与限制

- 已直接读取/计算：
  - `SMC_v4@67c773d` 全部 `smc_e2e/*`、`configs/e2e_bybit*.yaml`、`tests/`、`docs/E2E_ARCHITECTURE.md`、`docs/E2E_BYBIT_RUNBOOK.md`、`reports/e2e/bybit_v1_v5/*`/`ledger.jsonl`；当前工作区 diff/new files 已读。
  - `/tmp/smc_v5_auto@299e13d` 的 `params.py`、`live/{bybit_smc_v5_live,smc_core}.py`、`ml/{labels,evaluate,gates,dataset,contracts,config,scaling,registry,ledger,selection}.py`、`bybit_lab/{smc/simulator,automation/sync_bybit_ohlcv}.py`、`autoresearch/{0.constitution,realism,windows,port_strategy,bench_recent}.py`、`scripts/backfill_funding.py`。
  - `/opt/smc-governance` 的 README/LOCK/policy/v1/*.json/gatekeeper.py（全文含 `_verify_*`/`_unlock_check`/`_append_audit`）/state 权限与 audit.jsonl。
- 只读网络探测（2026-12-26 ~15:48–16:00 UTC）：
  - Bybit `/v5/market/kline` interval=1（limit 1000/2000→1000；2021-12-21 起 BTC/ETH/BNB）、`/v5/market/mark-price-kline`（1000/页，2021 起）、`/v5/market/funding/history`（200/页，2021 起）、`/v5/market/recent-trade`（1000 条约 140s，start 参数无效）、`instruments-info`；Bybit docs rate limit（600 req/5s IP）；public archive HEAD/CSV header（`BTCUSDT2024-01-01.csv.gz` 等）。
  - PyPI JSON `nautilus-trader==2.0.0rc12` metadata/wheels/requires_python；Nautilus docs/raw GitHub `backtest_high_level` 示例与 Bybit integration raw doc；sdist 中 `adapters/bybit/__init__.py` 导出类；当前 rdagent env 无 nautilus/polars。
- 只读测试：`PYTHONDONTWRITEBYTECODE=1 ... -m pytest tests/test_labels_simulator.py::test_simulator_fallback_adverse_gap_fills_at_open -q -p no:cacheprovider` → **1 passed**（当前工作区代码；未跑全套；未改源码/治理目录）。未运行真实 1m 全量下载、未运行 Nautilus（无 v2 环境）、未运行 holdout unlock/eval（policy 禁止）、未修改 `/opt`。
- 估算性质：1m 存储/下载耗时基于 15m B/row 与 1000/page 的算术外推（`[INFERENCE]`）；实际受网络/端点限速/压缩/API 返回影响。当前工作区有他人并发未提交改动，若其继续修改，行号/实现可能随快照变化。
