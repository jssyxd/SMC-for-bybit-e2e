# Round 4 — PDF 主线一致性审计 + 1m/Tick / NautilusTrader v2 / Locked Holdout / Protected Gatekeeper 实施规格（arch-tutorial）

- 性质：只读审计 + 实施规格；**未修改 repo、protected、governance 或数据**。
- 审计对象：
  - `SMC_v4` branch `e2e-bybit` @ `67c773d`（V5 exits + 非冻结 `u_max/c_max` per-fold gate，用户提供 45 tests pass）。
  - `/tmp/smc_v5_auto` branch `automation/deterministic-research-loop` @ `299e13d`。
  - `/tmp/e2e_scaling_law.txt`（87 页 PDF 对话全文，重点覆盖第 1–4998 行）。
  - 当前 `.herd-e2e/E2E_CONTRACT.md`、`SMC_v4/docs/E2E_ARCHITECTURE.md`、`SMC_v4/docs/E2E_BYBIT_RUNBOOK.md`、`SMC_v4/reports/e2e/`。
- 本机只读事实：当前用户 `da`（`uid=1000`，属于 `sudo` 组）；`/home/da/iflow/rdagent-crypto-SMC/governance` 尚不存在；`.venvs/nautilus-v2/` 为空占位；`conda rdagent`/`rdagent4qlib` 均为 Python 3.10.22；Bybit governed lake 仍只有 15m/30m/1h/4h + funding（无 1m/mark/trades）；`nautilus_crypto_pipeline` 只有 2024 Q1 的 1m releases（BTC/ETH/SOL，无 BNB），不能当作全量 1m 湖。

---

## 0. 总结判断

1. **确定性 LLM-free 主线与 PDF 一致；但“验收主权”仍不在独立 Gatekeeper / NautilusTrader 手中。** 当前 `smc_e2e` 已把 V5 退出语义、非冻结 `u_max/c_max`、purge/embargo、label maturity、LightGBM meta-label、fail-closed gate 落到可运行代码，且最新实测 **B0/B1 均为 REJECT（无 alpha）**，没有伪造正收益，这一点符合 PDF 的诚实研究要求。
2. **最新版 `67c773d` 仍有 5 个必须尽快修的实质问题**（不是文档瑕疵）：
   - `.herd-e2e/E2E_CONTRACT.md` 是旧契约（50% + breakeven、全 taker 退出），与 67c773d 代码/文档脱节，必须由 root-owned `governance/policy/v1` 替代。
   - `u_max/c_max` 的 per-fold 选择默认发生在 **train 窗口本窗（in-sample）**，不是 validation/内层 CV；30 组网格×13 fold 的多次检验没有 DSR/PBO、没有完整 trial ledger、无合格点还会回退默认 gate。
   - `TP1_FALLBACK`（stop-market 语义）在 label 与 simulator 中都**没有 adverse gap 成交**（`gap_open=None`/未传 `bar_i`），跳空回落时会高估收益。
   - funding 仍按固定 8h 数量核对、用 bar close 近似 mark price；`funding_complete` 只查事件数量而非逐事件覆盖/真实 interval；label 与 simulator 的 timeout 顺序在 `label_max_hold_bars>0` 时不一致，且 boundary force-close 可能多计 exit-ts 的 funding。
   - pipeline 先 audit 再重新读文件（hash TOCTOU），自己写 `summary.json`/gate 结论，ledger 写入失败被 `except: pass` 吞掉；`models/registry.py` 的 `ACTIVE.json` 仍可被 `da` 改写，不满足“独立 Gatekeeper + root-owned immutable”。
3. **PDF 的 M0+M1 优先级没有被满足**：PDF 明确要求先把「Gate/Holdout 保护、数据合同、NautilusTrader 唯一回测语义、1m/Tick 成交仿真、真实 funding settlement」做成可信底座，再谈 LLM/RDAgent/DreamerV3/Scaling。当前进度相当于“research prototype + deterministic loop”，下一步应按本文 §4 的阶段顺序补齐，而不是继续加 Agent/大模型。
4. **1m/Tick、Nautilus v2 parity、锁定 holdout、root-owned Gatekeeper 四件事必须一起设计**，否则会互相污染：holdout 从 **2026-12-25T00:00:00Z** 开始（今日已 2026-12-26），任何之后的数据采集必须立刻路由到 holdout vault；research lake 永远冻结在 holdout_start 之前，不能再用“刷新数据”把 holdout 数据混入研究窗。

---

## 1. PDF 8轮主线 vs 最新版一致性审计

### 1.1 逐主题对照

| PDF 主题（`/tmp/e2e_scaling_law.txt`） | PDF 的核心校准 | 最新 `SMC_v4@67c773d` 状态 | 一致性 / 结论 |
|---|---|---|---|
| ① E2E / Model-Based RL / Scaling Law 概念 | E2E 最终看扣费后净收益；Scaling Law 在金融中必须实证（Sharpe/EV 未必幂律）；先验证数据/模型 scaling 与净 EV（lines 1–230, 901–980, 1925–1940） | 尚无 scaling 实验模块；只有单 LightGBM meta-label `win` 分类；实测 B0 9,809 笔、B1 1,845 笔均负 EV（`reports/e2e/bybit_v1_v5/summary.json`） | **概念一致但未实施**；当前不应急着上 DreamerV3/PPO，先做 scaling 基础设施与 Nautilus 语义对齐；不要把 B1 叫完整 E2E Policy（它只 gate 入场） |
| ② 开源方案（TorchTrade/Dreamer/FinRL 等） | 可直接部署的完整 E2E 很少；TorchTrade/DreamerV3 只作学习/实验，不建议先引入大框架 | 未引入外部 RL 框架，复用 pandas/numpy/lightgbm/scipy，符合低资源约束 | **一致（保守正确）**；保留“先用小型可复现实验”的路线，避免为了“E2E”引入一整套未验证的 RL 框架 |
| ③ SMC_v4 → E2E 目标架构 | 分层：Market Encoder → World Model → Actor/Critic；风险/执行/订单状态机独立；模型不能改风控/成本/杠杆（lines 631–1009, 1216–1300） | 当前是 rule signal + LightGBM meta-label；risk/execution/frozen geometry 分离（`config.py`、`risk/engine.py`、`execution/bybit.py`）；但没有独立 Portfolio/Execution 状态机与统一 Nautilus 语义 | **架构方向一致，层级只完成最小 1.5 层**；下一步先补 Nautilus/order state machine/独立 Gatekeeper，再考虑 TCN/World Model |
| ④ 抛弃 autoresearch 抽卡，改确定性 LLM-free 闭环 | Python 做训练/评估/Gate/Registry；Agent 仅低频提假说；失败/丢弃/编辑实验都记录；Gate/成本/风控不能由 Agent 改（lines 1760–2400, 2890–3050） | `smc_e2e` 无 LLM 依赖、YAML 配置、固定流程、immutable fold registry、JSONL ledger；但 `u/c` 选择在 train 本窗、ledger 异常被吞、Gate 自己算自己写、无独立 Gatekeeper/ExperimentSpec | **主线一致，治理缺口明显**：需要 P0 修 `gate_tuning` 选择口径 + root-owned Gatekeeper/证据链；不要因为 45 tests 通过就宣称治理完成 |
| ⑤ NautilusTrader + RDAgent 重构 | Nautilus 唯一交易/回测语义；1m/TradeTick/QuoteTick + MarkPrice + funding settlement；标签/回测/实盘同一路径；RDAgent 只生成 ExperimentSpec，且不得改 Gate/风控/成本/Holdout（lines 2400–3300, 3790–4140） | 当前纯 Python 15m bar simulator 仍是研究引擎；`labels/triple_barrier.py` 与 `backtest/simulator.py` 是两套并行实现；无 1m/Tick；funding 用 close/8h；`execution/bybit.py` 是自建 REST payload+dry-run wrappers；无 ATR/Nautech 官方 Bybit Adapter；无 RDAgent/ExperimentSpec | **明显偏离**：当前只能标为“研究快速回测”，不能作为最终验收语义；自建 `execution/bybit.py` 不应再扩张；RDAgent 必须等 Gatekeeper/ExperimentSpec 完成后再接，且只离线提案 |
| ⑥ NautilusTrader 2.x / Nautech 仓库盘点 | 2.0.0rc 不用于真实资金；独立 Python 3.13–3.15 环境；Bybit 官方 Rust Adapter/BacktestNode/ParquetDataCatalog/Testkit 直接用，不要自己重写 Adapter；Bybit 无原生 OCO，必须自管订单状态机；funding settlement 是账户调整不是 OrderFilled（lines 3430–3780, 4070–4260） | `.venvs/nautilus-v2/` 只有占位文件；当前 conda Python 3.10；按用户新信息 2.0.0rc12 已发布，PDF 提及 rc11（Python 3.13–3.15）；当前没有 `BacktestNode`、`ParquetDataCatalog`、Bybit Adapter、Testkit 任何接入 | **未开始**；需按 §4.B 建独立环境并 pin `2.0.0rc12`；旧 1.221 VPS 服务保持独立，不混装、不同时大迁移 |
| ⑦ 五层可观测性 / 证据链 | 五层：基础设施/调用链(Agent+数据+训练+回测)/质量/业务/证据与治理；统一 ID、Metrics/Logs/Traces、两种 Replay（Audit Replay vs re-execution）、缺失证据 → `UNVERIFIABLE`、Gatekeeper 独立验收（lines 4333–4998） | 当前有配置 hash、`data_audit.json`（含每文件 sha256 `data/bybit.py:266,302`）、`panel_manifest`、registry manifest、`ledger.jsonl` 摘要；无统一 cycle/experiment/run/artifact/decision/trace_id，无事件表/哈希链，无 Replay，无独立 Gatekeeper；`.herd-e2e/E2E_CONTRACT.md` 已过期，`pipeline:655-679` 吞 ledger 异常；`models/registry.py:121-129` 的 `ACTIVE.json` 是普通文件可被 `da` 写 | **基础存在但未达 PDF 的 M0 证据链**；下一阶段先把 governance/policy + 独立 Gatekeeper + 统一 manifest/trace/Replay 做出来，后面再考虑 dashboard/外部可观测性工具 |

### 1.2 最新版 SMC_v4 与 SMC_v5 automation 的关键差异

| 维度 | `SMC_v4@67c773d` | `SMC_v5@299e13d` | 结论 |
|---|---|---|---|
| 退出语义 | V5 live 语义已落地：TP1 30% limit maker / TP2 70% market taker / SL market / TP1 fallback at TP1 / 不保本（`labels/triple_barrier.py`、`simulator.py`、`configs/e2e_bybit.yaml`）；但 fallback gap bug 仍在 | `live/bybit_smc_v5_live.py` 是参考实现；`bybit_lab/smc/simulator.py:358-362` 同 bar TP2 仍错误地用 `maker=True` 且 fallback/TP2 market 缺 `gap_open`（`:420-430`）；`ml/labels.py:183,199` 已按 `not tp2_market` 处理（好），但 fallback `leg(tp1, ..., False)` 无 `bar_i`、无 gap（`:203`）；`port_strategy.py:52` 仍 `HOLD_BARS=96`，TP2 在 `:356,375` 固定 maker，早于 V5 live 语义；`ml/labels.py:234` 仍用固定 `FUNDING_INTERVAL_MS` 和 duration floor 估事件数 | **SMC_v4 的 label/simulator 已比 V5 研究文件更接近 V5 live 语义**；但两边都需修 fallback gap、funding 事件账本和真实 gap 规则；不能直接抄 V5 `port_strategy.py`/`simulator.py`/`labels.py` |
| 非冻结 `u_max/c_max` | 已有 `GateTuningConfig`、`gate_tuning.py`、候选池 envelope (`features/smc.py:160-239`)；per-fold 网格选择；但 `selection_split: train`（in-sample）+ 无 trial ledger/DSR | `autoresearch/port_strategy.py:68-77,462-523` 使用宽候选池 + 30d validation 选择 `(u_max,c_max,min_score)`，更接近 PDF 的 validation-only；仍有失败回落默认 `(0.30,0.30,60)`（`:485-486`） | **SMC_v4 需把选择窗口从 train 改为 validation/内层 purged CV，并记录全部 trial**；可借鉴 V5 的宽候选池思路，但不要引入其 96-bar timeout / 4 concurrent / 8h 假设 |
| 确定性闭环 | 单一 `python -m smc_e2e e2e`；LightGBM meta-label；无神经网络/Scaling；输出 `summary.json` + ledger | `scripts/e2e_cycle.py` 有 MLP/TCN/Transformer、folds/scaling/infer/status、SQLite ledger、fold artifacts registry、Kaggle packaging；`87462b2` 新增 `ml/windows_full.py` 全历史窗口 + `scripts/backfill_funding.py` 补 funding；README 仍写 funding starts 2025-09-10（`README.md:40`）与 `docs/E2E_ARCHITECTURE.md:25`，已与最新代码/补全事实脱节 | **SMC_v5 在“模型家族/Scaling/Kaggle/窗口协议”领先；SMC_v4 在“V5 exits + 透明候选/门控/可读性”领先**；下一步应合并优点而非整分支搬迁 |
| fail-open 缺陷 | `pipeline:489-493` `insufficient_val` abstain；`metrics.py:245-263` fold_stats/funding 缺失 fail-closed；`gate_tuning` 无合格网格回退默认；ledger 异常吞掉 | `ml/evaluate.py:449-463` 训练异常 `fit_result=None` → `_resolve_signal_fn` 返回 None → 原生 SMC fallback 并标 `native_gate_fallback`（污染统计）；`ml/gates.py:133-138` funding_coverage=None 默认 `status="OK"`；`ml/labels.py` 有 `funding_complete` 但 `ml/dataset.py:81` 只用 `valid`，未过滤 funding 不完整标签；`ml/labels.py:234` 用 `FUNDING_INTERVAL_MS` 粗估 | **绝不能把 V5 `ml/evaluate.py`/`ml/gates.py`/`ml/dataset.py` 直接搬入 SMC_v4**；SMC_v4 现有 fail-closed 点应保留，并补 `gate_tuning` 无证据 fail-closed、funding event 级校验 |
| 数据/1m/Tick | 只有 15m/30m/1h/4h + funding；`data/bybit.py` 无 1m，`parquet_path` 明确拒绝 1m（`:76-80`） | `sync_bybit_ohlcv.py` 只同步 15m + 可选 15m mark + funding；`SYMBOLS_DEFAULT` 仍含 SOL（`:42`），`INTERVAL="15"`（`:43`），`FUNDING_INTERVAL_HOURS=8`（`:51`）；无 1m/逐笔成交/recent-trade；现有 `nautilus_crypto_pipeline` 只有 2024 Q1 1m releases（BTC/ETH/SOL，无 BNB） | **两边都没有 1m/Tick 完整数据**；需要新 collector，而不是改 README 伪称已有 |
| 实测结果/文档 | `docs/E2E_ARCHITECTURE.md:158-186` 与 runbook 报告 13 folds、B0/B1 REJECT；实测 `reports/e2e/bybit_v1_v5` B0 9,809 笔净 −97,938.85，B1 1,845 笔净 −60,470.98 | V5 README 引用旧 2025-09-10 funding 协议、S1/S2 50/50 slice 结果、旧 NO-GO；`ml/evaluate` 本轮仍是 NO-GO | 两边都诚实 NO-GO，但**不得把旧 exits/旧 gate 的数字当作当前 67c773d 的证据**；报告必须注明 config_hash、run dir、exit policy、holdout status |

---

## 2. 当前 `SMC_v4@67c773d` 审计发现（按优先级，具体到字段/函数）

### P0 — 阻塞下一步可信验收

1. **契约文件过期，必须作废/替换为 `governance/policy/v1`**
   - `.herd-e2e/E2E_CONTRACT.md`（2026-12-26 22:36，228 行）仍写 `tp1_fraction=0.50, breakeven_after_tp1=True`、退出全 taker、旧 `gate_verdict(min_profit_factor=1.05, max_drawdown_pct=0.25)`、旧 `simulate_trade(bars, bar_idx, ...)` 签名、旧 `build_candidates` 仅 `gate_passed`；与 `67c773d` 的 `config.py:95-100`、`labels/triple_barrier.py`、`gate_tuning.py`、`pipeline/e2e.py` 及 `docs/E2E_ARCHITECTURE.md` 不一致。
   - **要求**：标记 `.herd-e2e/E2E_CONTRACT.md` 为 `superseded`，以 root-owned `governance/policy/v1/policy.yaml` + JSON schema 为唯一契约；任何新代码/测试只能引用 policy v1；旧文件保留只作历史。

2. **`u_max/c_max` per-fold 选择在 train 本窗（in-sample）做，且无多重检验/试验账本**
   - `configs/e2e_bybit.yaml:109-118` `selection_split: train`；`pipeline/e2e.py:447-453` `sel_mask = train_window_mask`；`gate_tuning.py:52-147` 对 `u_max_grid × c_max_grid`（6×5=30 点）按 `mean(net_r)-1.96*std/sqrt(n)` 选最高；13 fold = 390 个隐含试验，但 `reports/e2e/ledger.jsonl` 只记录每 fold 选中的 `(u,c)`，不记录所有网格 trial，无 DSR/PBO/defleur；`select_gate_params` 在无合格点（`:118-128`）回退到默认 `(0.30,0.30)`，若后续进入 B1 统计，会与“无证据”混在一起。
   - **要求**：`selection_split` 强制 `validation` 或内层 purged/embargoed CV（train fit / 内层 val 选），禁止用 train 本窗报“样本外有效”；所有网格/trial 写入 root Gatekeeper 可见的 trial ledger；无合格点 → 该 fold `ABSTAIN`（或只作 B0 规则基线并明确标记 `unvalidated_gate`），不得产 B1 信号；在 policy 中预注册网格/目标函数与多重检验校正（至少记录 `n_trials`，加 DSR/PBO 或月度 block bootstrap）。

3. **独立 Gatekeeper 与证据链缺失；pipeline 自算自写**
   - `pipeline/e2e.py:330-347` 先 `audit_universe`（算 sha256）再 `prepare_panel` 重新 `load_bars`，无 hash 二次比对（TOCTOU；`prepare_panel:85-91`）；`pipeline:553-579` 自己算 B0/B1 metrics/verdict；`pipeline:654` `write_manifest(out)` 由 `da` 可重写；`pipeline:655-679` ledger 写入失败 `except Exception: pass`；`models/registry.py:121-129` `ACTIVE.json` 是普通文件，`da` 可改；当前无 ExperimentSpec 校验器、无 root-owned decision/evidence 集合、无 Replay。
   - **要求**：候选运行只写 `submission`；独立 root Gatekeeper 从原始 data + trades/legs 重算指标/gate；任何 ledger/manifest 写入失败必须 `UNVERIFIABLE`；registry 激活/Champion 只能由 root Gatekeeper 的受控审批写入（见 §4.D）。

4. **TP1 fallback 的 adverse gap 未建模（label 与 simulator 都有）**
   - `labels/triple_barrier.py:256-258` `leg(remaining, tp1, ts, "TP1_FALLBACK", is_maker=False)` 未传 `gap_open=o`；`simulator.py:423-426` `close_leg(..., pos.tp1, ..., "TP1_FALLBACK", maker=False)` 也未传 `gap_open=o`；`labels.py`/`simulator.py` 的 SL/TP2 有 `gap_open` 逻辑，fallback 没有。
   - 语义：fallback 是 live 端 `reduce-only STOP_MARKET trigger=TP1`。多头回落时若 bar 开盘跳空低于 TP1，stop-market 在开盘附近成交，不是 TP1；空头跳空高于 TP1 同理。当前按 TP1 成交是**乐观偏差**。
   - **要求**：fallback 传入 `gap_open=o`（或统一 market/stop 成交函数），补 long/short gap fixture；同时修 `close_leg`/`leg` 的 TP2 market / fallback 规则并在 policy 中明确“有利 gap 是否按 trigger 保守、adverse gap 按 open”。

5. **Funding 仍为固定 8h 数量核对 + bar close 代理，且多处逻辑重复**
   - `config.py:63,329` 固定 `funding_interval_hours=8`；`labels/triple_barrier.py:74-79` `_expected_funding_count` 按 8h grid 数量；`:282-286` `actual_events >= expected`；`simulator.py:215,270-276` 同样按 `funding_step` 与 `pos.funding_events` 数量；`pipeline/e2e.py:94-117` `_annotate_funding_complete` 再算一次 8h 数量；`data/bybit.py:281-299` `_audit_funding` 只取 median interval，不验证每事件 interval 连续性/逐事件覆盖；`features/panel.py:191` `rolling(3)` 固定 3 个 8h 事件=24h；funding 价格 all 用 bar close（`labels:199`、`simulator:467`），不是结算时 mark price。
   - **要求（按 PDF lines 2690–2790, 4180–4260）**：每个 symbol 保留真实 `funding_interval_hours`；按真实结算事件序列核对持仓区间覆盖，不按 duration/8h 估计；逐事件校验 `ts_event`、`funding_rate` 有限、interval、覆盖证明；缺失/不完整事件使 label `funding_complete=False` 且训练/评估 fail-closed；进入 Nautilus parity 时使用 mark price + Funding Settlement 账户调整，不再以 close 代理作为最终验收；把重复的三处 funding complete 计算收敛为单一函数/账本。

6. **`label_max_hold_bars > 0` 时 label 与 simulator 顺序不一致；boundary 强制平仓可能计入 exit-ts funding**
   - `labels/triple_barrier.py:267-271` 在 timeout 前先 `apply_funding(ts, c)`，所以 close-at-timeout bar 的 settlement 计入；`simulator.py:397-400,437-441` 在 exits 阶段先 `close_leg(...TIMEOUT)` 并 `finalize`/`pop`，之后 `:454-470` funding loop 不会对该仓计入 exit ts；`validate_config` 只检查 `label_max_hold_bars >= 0`（`config.py:407-409`），没有限制 0。
   - `simulator.py:455-470` 在最后一根 bar 对仍持仓先计 `(prev_close, ts_ms]` 的 funding，`:580-590` 再 `END_OF_WINDOW` 平仓；若 `ts_ms` 正好是 funding settlement，事件被计入，但 policy/labels 窗口是 `[entry_close_ms, exit_close_ms)`，exit ts 应排除。
   - **要求**：v1 policy 强制 `label_max_hold_bars == 0`（或明确一个实现并在 label/sim 共用同一事件顺序）；boundary force close 前先停 funding/排除 exit ts；补 timeout 与 boundary 的 parity test。

7. **Holdout 边界未固化，未来数据没有隔离**
   - 当前 `configs/e2e_bybit.yaml:77-79` `walkforward.end: 2026-12-24`，但未定义 holdout；`config.py:398-407` 不限制 `end` 不能进入 holdout；`data/bybit.py` 的 `load_bars` 可读任意时间；`docs/E2E_ARCHITECTURE.md:201-204` 自己承认没有独立冻结 holdout；当前数据止于 2026-12-23 20:45（15m）/12-24 16:00（funding），尚在 holdout start 之前，但今日 2026-12-26 开始刷新就会污染。
   - **要求**：立刻设置 `holdout_start=2026-12-25T00:00:00Z`, `holdout_end=2027-12-25T00:00:00Z`；research snapshot 冻结 ≤12-24/25 边界；所有新采集时间 ≥ holdout_start 路由到 root-only vault；`validate_config`/`load_bars`/`audit_universe` 强制 research 不可读取/训练 holdout（见 §4.C）。

### P1 — 重要但可排在 P0 治理/fallback 之后

8. **指标口径与 PDF L1 不完全一致**
   - `metrics.py:71-102` `bootstrap_month_lcb` 按 `exit_ts // (30*DAY_MS)` 分 30 天桶，不是 UTC calendar month；`metrics.py:88-94` 少于 2 桶时回退到 5-trade block bootstrap，静默换口径；`metrics.py:37-64,158` 的 `bootstrap_net_lcb` 是 **5-trade** block，不是 PDF 的 **5-day** block；`metrics.py:105-207` maxDD/Sharpe 基于已实现 PnL 累计（`initial_equity + cumsum(net)`），非持仓 MTM 权益；`round_metrics` 的 Sharpe 仅计有交易日期，未按完整日历日；gate 无 `min_month_clusters`（V5 L1 为 ≥6、≥40 笔、5d block LCB、month cluster LCB、funding valid）。
   - `metrics.py:210-266` 当前 gate 缺 `fold_stats` 时 fail-closed 已修复（好）；`profit_factor` 等阈值与 policy 不同（当前 `config.py:210-220` 100 笔/PF 1.2/DD 0.20；V5 是 40 笔/PF>1.2/DD≤20%/5d block/month cluster）。**要求**：policy 里冻结定义与阈值；实现 calendar-month cluster、5-day block bootstrap（或明确 pre-register 的等价块）、滚动/日内 MTM 权益；Gatekeeper 独立重算；不要同时用两个未命名口径。

9. **候选池/文档数据不一致**
   - `features/panel.py:175-183` 当 `gate_tuning.enabled` 时 `env_u = max(max(grid), strategy.u_max)`、`env_c = max(max(grid), strategy.c_max)`；因此 `configs/e2e_bybit.yaml` 默认（0.30/0.30）得到 88,704 candidates，而 `configs/e2e_bybit_v4_logrun.yaml`（0.35/0.40）实际得到 106,419 candidates（实测 `reports/e2e/bybit_v4_logrun_v5/summary.json` candidate_stats；B0/B1 因选中 gate 都在 grid 内而相同 9,809/1,845）。但 `docs/E2E_ARCHITECTURE.md:158-167`、`E2E_BYBIT_RUNBOOK.md:111-115` 写“both configs identical / candidate envelope 88,704”。
   - **要求**：候选池 envelope 必须由 policy 预注册（不要依赖 default u/c 漂移），或至少把每 config 的实际 envelope 写入报告并修文档；`candidate_stats` 与 `gate_tuning.csv` 作为 Gatekeeper 输入。

10. **特征/缺失值静默零填充**
    - `features/panel.py:182-203` funding 缺失时返回全 0 特征，且 `funding_rate_mean_24h` 固定 `rolling(3)`；`features/panel.py:332-338` 先记录 `features_complete=False` 再 `fillna(0.0)`；`models/meta_label.py:39-45` 再次 `x[~np.isfinite(x)] = 0.0`。训练 `pipeline:430-438` 用 `features_complete & funding_complete` 过滤，但推理 `sig_map` 只过滤 `feat_ok`，未检查 funding / model NaN；且 MTM 缺失特征用 0 不是 fail-closed。
    - **要求**：推断路径缺特征/缺 funding → ABSTAIN 并记录原因；panel 不静默用 0 补缺失（至少输出 mask，训练丢弃，推理拒绝）；funding feature 按真实时间窗（24h）而非固定 3 个事件计算。

11. **`risk.engine` / `execution.bybit` 小仓与订单语义**
    - `risk/engine.py:65-86` `split_exit_qty` 在 `q <= min_q` 时返回 `(q, 0)`，label 固定按 30%/70% 数量（`labels:148-150`）；小仓位时实盘/回测腿数不一致（当前 `simulator:325-326` 用 split_exit_qty，labels 不用）。`execution/bybit.py:78-152` 自建 Bybit payload 构建器只覆盖 REST；无订单状态机/WS/成交回报/对账/重连/部分成交；`BybitV5Client.get_klines` 只 `limit` 默认 200，无 `start/end` 分页、无 recent-trade/mark-price/funding history；`BybitV5Client`/`DemoExecutionAdapter` 的“demo/live guard”仅环境变量 `E2E_ALLOW_BYBIT_LIVE=1`，任何能设环境变量的 agent 均可绕过；`ACTIVE.json` 可写。
    - **要求**：v1 研究阶段把 `execution/bybit.py` 标为 demo-only legacy seam；最终执行/回测以 Nautilus v2 official Bybit Adapter 为准；Policy 层强制 `qty_tp1/qty_tp2` 拆分规则统一（labels/simulator/live），小仓策略（拒绝/全 TP1/调整）预注册并测试；live 解锁改由 root/secret 控制，非 agent 环境变量。

12. **lightgbm / threshold / 模型限制**
    - `models/meta_label.py:159-172` 同时设 `subsample`+`bagging_fraction`、`colsample_bytree`+`feature_fraction`（重复别名，浪费参数/易误解）；没有样本唯一性/recency 权重、概率校准、Brier；只训练 `win` 二分类，与 PDF 的净 R 直接目标不同；`choose_threshold` 在 val 上逐个 grid 选最高 `net_expectancy`，无可信下界/稳定性/平台化；`pipeline:482-537` 只有 val_sufficient 才产出，已修；但 train 阈值/门控选择仍有 in-sample u/c 问题。
    - **要求**：policy v1 把 LightGBM 标为 meta-label 基线；下一步 ExperimentSpec 允许 `net_r` 回归/加权分类/校准对齐，所有 trial 计 N；阈值选择用 val LCB/平台规则并记录；不在 test/holdout 选阈值。

13. **数据质量/审计细节**
    - `data/bybit.py:145-177` `load_bars` 的 `root = data_root or DEFAULT_DATA_ROOT` 不读 env（由 `load_config` 负责；直接调用模块的人可能误用默认根）；`data/bybit.py:76-80` `TF_MS` 无 `1m` 且拒绝 1m；`audit_universe` 对 1h/4h 只验证存在，未校验 HTF 末尾比 15m stale 约 1.5 天的窗口（`docs` 已承认）；`data_audit` 不检查 snapshot policy/holdout 边界；`_file_sha256` 是审计时哈希但后续读取不复核。**要求**：policy 明确数据根只来自 root-owned 配置/snapshot；新增 `1m` 数据类型；audit 输出 stale HTF 告警/拦截策略；提供统一 `load_snapshot(manifest)` 强制 SHA 校验。

14. **`pipeline` / `docs` 仍残留旧约定与易混口径**
    - `.herd-e2e/E2E_CONTRACT.md` 旧；`docs/E2E_ARCHITECTURE.md:164-167` candidate envelope 写 88,704（v4_logrun 实际 106,419）；`reports/e2e/bybit_v1`/`bybit_v4_logrun` 旧 exits 产物仍在同目录（合理保留但报告必须显式标 legacy）；`pipeline/e2e.py:288-312` `run_baseline_backtest` 用默认 gate、不走 per-fold gate，容易与 E2E B0 混淆；`docs` 称 `tests/ 45 tests` 与当前用户提供一致，但测试不含 1m/Tick/Nautilus/Gatekeeper/holdout/root 权限测试。

15. **未发现但需保持的既有修复（避免回退）**
    - `walkforward.matured_mask` 默认 `require_valid=True`（`walkforward.py:101`）且 pipeline 用 `base_ok = filled & valid & feat_ok & funding_ok`，`insufficient_val` abstain (`pipeline:489-493`)，`metrics.gate_verdict` 缺 fold_stats/funding fail-closed (`metrics.py:245-263`)，`simulator.py:307` boundary_close 不更新连亏 (`update_streak=not boundary_close`)，`data/bybit.py:266,302` 已有 sha256，`provider` 无 LLM 依赖。这些是当前资产的正向点，下一步改造必须保留并测试。

---

## 3. 四个新需求的实施规格

### 3.A ① 1m/Tick 数据补齐（Bybit 1m kline / mark / recent-trade / collector）

#### 目标与边界

- **必须补齐**：BTC/ETH/BNB 三个 Bybit 线性永续的 **1m kline** 全历史（至少与现有 15m 同起点 2021-12-21 起，到 research snapshot 截止 <2026-12-25）、**1m mark-price kline**（用于 funding 结算价/触发 MarkPrice 的近似）、**真实 funding settlement 事件**（已有但需保留 per-symbol interval/事件证明）、**instrument metadata**、以及 **TradeTick / recent-trade**（能获取的历史/前向数据）。
- **不要混淆数据事实**：
  - Bybit V5 `/v5/market/kline` 支持 `interval=1`、`start`/`end`、每页最多 1000 条，可回补历史 1m；返回 `[start, open, high, low, close, volume, turnover]`，**不要伪造 taker buy volume**（Bybit kline 不提供；已有 `ingest_bybit_ohlcv.py` 也明确说明未合成）。
  - Bybit V5 `/v5/market/recent-trade` 只返回**最近**成交（limit 上限 1000 条量级），**不是可深分页的历史逐笔接口**；历史 tick 深度只能依赖 Bybit 公共归档（如 `public.bybit.com/trading/<SYM>/<SYM>YYYY-MM-DD.csv.gz`，现有 `nautilus_crypto_pipeline/scripts/bybit-data-downloader/bybit_futures_trades.py` 可作参考/需验证来源与字段）或将来自 WS `publicTrade.{symbol}` 的前向采集，不能声称 recent-trade 能补齐 2021–2026 全历史。
  - 现有 `nautilus_crypto_pipeline` 的 `releases_dist` 只有 2024 Q1 BTC/ETH/SOL 的 1m 包（无 BNB），不是新的观测 source；不得直接当作全覆盖。
  - current governance lake：`bybit_perpetuals/<SYM>/<tf>/<SYM>_<tf>.parquet`；1m/tick 应作为**新增数据集**，不要覆盖 15m。
- **Holdout 路由必须同步**：从 `2026-12-25T00:00:00Z` 起（bar close/event ts 对应边界规则见 §3.C）所有新增数据写入独立 root-owned holdout vault，不写 research lake；research snapshot 永远只含 `< holdout_start` 数据，冻结在 root-owned manifest 下。

#### 数据分层与路径规格

```
Raw (append-only bronze, da/runtime-writer may write; hashes recorded)
  /home/da/iflow/database/01_raw_lake/bybit/linear/{SYM}/1m/{SYM}_1m_raw.jsonl.gz
  /home/da/iflow/database/01_raw_lake/bybit/linear/{SYM}/mark_1m/{SYM}_mark_1m_raw.jsonl.gz
  /home/da/iflow/database/01_raw_lake/bybit/linear/{SYM}/trades/{SYM}_YYYY-MM-DD_trades_raw.jsonl.gz
  /home/da/iflow/database/01_raw_lake/bybit/linear/{SYM}/recent_trades/{SYM}_YYYYMMDDTHHMMSSZ_recent_trade_raw.jsonl.gz
  /home/da/iflow/database/01_raw_lake/bybit/linear/{SYM}/funding/{SYM}_funding_raw.jsonl.gz
  /home/da/iflow/database/01_raw_lake/bybit/linear/{SYM}/instruments/{SYM}_instruments_YYYYMMDDTHHMMSSZ_raw.json
  /home/da/iflow/database/01_raw_lake/bybit/manifests/<dataset_id>.json

Governed research snapshot (frozen read-only; root-owned for v1 policy)
  governance/datasets/research-2026-12-24/<same layout as current bybit_perpetuals + funding_rate_bybit>
  (or approved pinned snapshot root; policy stores manifest sha256)

Governed live/lake (continues for post-holdout / future phases; not readable by research jobs if included in holdout window)
  /home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/bybit_perpetuals/{SYM}/1m/{SYM}_1m.parquet
  .../{SYM}/mark_1m/{SYM}_mark_1m.parquet
  .../{SYM}/trades/{SYM}_trades-YYYY-MM.parquet  (或 daily parquet，按文件大小选择)
  .../funding_rate_bybit/{SYM}/{SYM}_funding_rate.parquet

Governance holdout vault (root:root 0700; not accessible by research user)
  governance/holdout/v1/data/{bybit_perpetuals,funding_rate_bybit,mark_1m,trades}/...
  governance/holdout/v1/manifests/<snapshot_id>.json
```

#### Schema 规格（最小必需字段）

- **1m kline (research/live)**：`timestamp` int64 UTC ms（bar open）、`open/high/low/close` float、`volume` float、`quote_volume` float（Bybit turnover）、`source` optional metadata in manifest；`close_ms = timestamp + 60_000`。按 1m 网格严格递增、无重复、OHLC envelope、正价格、非负 volume、非负 quote_volume；`validate_bars` 通过 `TF_MS["1m"]=60000` 扩展。
- **1m mark-price**：`timestamp`、`open/high/low/close`（无 volume；不要把 mark 写成普通 kline 混用）、同样网格/正值校验；字段来源 `/v5/market/mark-price-kline?category=linear&symbol=...&interval=1`；如果 Bybit 返回区间限制，按 `start/end` 分页并记录每页 raw meta。
- **TradeTick**：`ts_ms` int64 exchange 成交时间；`symbol`；`side` ∈ {Buy,Sell}；`price` float；`size` float（base qty）；`trade_id` string（Bybit `execId`/`trdMatchID` 对应字段，按实际响应命名保留 raw 并以映射记录）；`tick_direction`/`seq` optional；严格按 `ts_ms` 非降序，按 `(symbol,trade_id)` 去重；按 UTC 日分区；**缺失日必须写入 manifest defects（不能静默连续）**。
- **RecentTrade snapshot**：同 TradeTick 字段 + `fetched_utc`；仅作 live/near-real-time 样本与 gap 观测，不标 full history。
- **Funding**：`ts_event` int64 ms、`funding_rate` float、`funding_interval_hours` int/float（per-symbol 实际值，不强制 8h）；可选 `mark_price`/`settlement_px` 字段若确由 Bybit 提供，否则单独关联 `mark_1m` 并在 manifest 标注“proxy until exact mark integration”。
- **Instrument metadata**：`symbol`, `category=linear`, `base_coin`, `quote_coin`, `settle_coin`, `price_tick`, `qty_step`, `min_qty`, `min_notional`, `max_qty`, `maker_fee`, `taker_fee`, `funding_interval_hours`, `launch_time`, `fetched_utc`, `source_hash`。每次变更/刷新保留版本，不覆盖历史 provenance。
- **Manifest（每个 dataset/snapshot）**：`dataset_id`, `schema_version`, `protocol` (`bybit_kline_1m_v1` etc), `source_endpoints`, `symbols`, `timeframe/intervals`, `start_utc`, `end_utc`, `files:[{path, sha256, rows, first_ts, last_ts, gap_count, duplicate_count}]`, `defects`, `holdout_boundary`/`in_holdout` flag, `generated_utc`, `code_commit`。任何行数/哈希/缺口异常 fail closed。

#### 模块 / CLI 规格（未来落点，不是本轮代码）

```
smc_e2e/data/
  collector.py        # Bybit public REST pagination, WS forward hook, rate limit/retry/backoff, atomic write + lock
  incremental.py      # cursor/watermark per dataset/symbol, resume after failure, holdout routing
  quality_1m.py       # 1m grid/OHLC/funding/mark/tick validation + 1m->15m rollup invariance
  catalog_builder.py  # Nautilus ParquetDataCatalog 导出（v2 env 运行；见 3.B）
```
CLI（建议 `python -m smc_e2e data ...` 或 `smc_e2e-collect`）：
- `collect klines-1m --symbols BTCUSDT ETHUSDT BNBUSDT --start 2021-12-21T19:30:00Z --end 2026-12-24T23:59:00Z --raw-root ... --out-root ... [--incremental]`（禁止 `--end >= holdout_start` 写入 research 根；自动路由/拒绝对 research 的 holdout 写入）
- `collect mark-1m --...`
- `collect funding --...`（按真实结算事件分页，不强行改为 8h；记录每 symbol interval）
- `collect instruments --...`
- `collect trades --start ... --end ... --source public-archive|recent-trade|ws --symbols ...`（明确 `source`；WS 前向常驻需单独 service/checkpoint；`recent-trade` 只产出 recent snapshot，拒绝 `--source recent-trade --full-history`）
- `sync-15m`（可保留现有 15m collector 但统一 manifest/holdout 路由；不要用 15m resample 生成 1m）
- `audit-dataset --manifest ...` / `build-catalog --dataset ... --catalog-root ...`

#### 验收标准（1m/Tick）

1. **1m 完整性**：BTC/ETH/BNB 各自 `[first_open,last_close]` 精确 60,000ms 网格，0 重复、0 gap、0 OHLC/volume 违规；首 bar 与现有 15m 起点对齐（至少不晚于现有 15m 首 bar；若 Bybit 实际上市早于现有数据，manifest 记录实际 first）。
2. **1m→15m rollup invariance**：对全部重叠区间按 UTC 15m 桶聚合，`open=first/open, high=max, low=min, close=last, volume=sum, quote_volume=sum` 与现有 govern 15m 对比；OHLC 精确/≤1 tick，volume/quote 相对误差 ≤1e-9（或 Bybit 返回精度内）；报告 mismatch 条数与原因；不通过则不得用 1m 替换 15m。
3. **Mark/funding**：每个 symbol funding event 在声明区间内逐事件覆盖；interval 与 metadata/事件间隔一致；rates 有限；1m mark 与 15m/1m kline 时间对齐；缺失/冲突 fail-closed。
4. **Tick**：若来源为 public archive，必须逐日校验 gzip/CRC、去重 `(symbol,trade_id)`、时间单调、无缺失日（声明覆盖内）；若仅有 forward WS/recent-trade，manifest 必须标 `full_history=false` + 覆盖区间，Nautilus 不得在这些区间宣称 tick 成交模拟；所有 tick 产出不进入 research snapshot（若时间 ≥ holdout）。
5. **Holdout 路由测试**：用合成时点测试 ≥`holdout_start` 的 bar/funding/mark/trade 永不写入 research 根；写入 holdout vault 权限/审计记录可查。
6. **性能/幂等**：backfill 可断点续传；重复运行不增重复行；atomic rename；flock 互斥；单文件 hash/行数写入 manifest；无 API key 需求，全部公开端点；限速/重试/日志可观测。
7. **No fabrication**：不得用 15m 插值/resample 伪装 1m；不得把 Binance/其他交易所数据标为 Bybit；不得用 recent-trade 宣称历史 tick；不得伪造 taker buy volume；Bybit V5 endpoint 字段以实际 raw 响应为准。

---

### 3.B ② NautilusTrader v2 Bybit parity（Python 3.13/3.14，`2.0.0rc12`）

#### 环境规格

- 新独立目录：`/home/da/iflow/rdagent-crypto-SMC/.venvs/nautilus-v2`（当前只有 `CACHEDIR.TAG`/`.gitignore`，尚未建 env）。
- Python：独立 `uv venv --python 3.14`（或 3.13；固定一个并记录 `python -VV`、Linux glibc、wheel tag）；不要复用 conda Python 3.10；不要与 `nautilus_trader==1.221.0` 混装（同名包）。
- 依赖锁定：**精确 pin `nautilus_trader==2.0.0rc12`**（用户给定最新已发布；PDF 中 rc11 仅历史参照；安装前检查 PyPI 版本/wheel 与 Python 3.13/3.14 兼容性，保存 `uv.lock`/`requirements-nautilus-v2.lock`、wheel hash、Python 版本）。禁止浮动 `--pre` / latest。
- 2.0.0rc 是 release candidate：**仅用于回测/Demo/Testkit，不得接真实资金**；旧 VPS 的 1.221 live 服务保持完全独立，不升级不混用。
- 官方组件优先：`nautilus_trader` 的 Bybit adapter（Rust/Python bindings）、`BacktestNode`、`ParquetDataCatalog`、`nautilus_trader.testkit`/testkit 事件收集（以安装版本实际导出为准，先做 import smoke 并把实际模块路径/版本写入 `parity_env.json`）；不要复制 PDF 中未经 rc12 验证的类名到业务代码。
- 环境 smoke 验收：打印 `nautilus_trader.__version__ == "2.0.0rc12"`；可导入 Bybit adapter/factories、`BacktestNode`、`ParquetDataCatalog`、testkit；跑官方最小 BacktestNode fixture；不联网（或仅使用 Testkit fixture）；生成 `parity_env.json`（python version, package version, hashes, OS/glibc, import paths）。

#### 架构与语义规格

1. **唯一语义权威**：NautilusTrader v2 Strategy + `BacktestNode`（或必要 `BacktestEngine`）为最终交易/回测裁判；`smc_e2e/backtest/simulator.py` 降级为 fast research/label proxy（保留但不得作为 L1/Gate 最终验收）。Nautilus Strategy 与 Python simulator 共用同一策略参数/信号（`StrategyConfig`, V5 exit params）与同一风险规则；最终只认 Nautilus 结果。
2. **同一 Strategy 多环境**：同一策略类在 BacktestNode（ParquetDataCatalog 15m/1m/TradeTick/QuoteTick/MarkPrice/FundingRate）、Bybit Demo TradingNode、未来 live 共用；禁止 `backtest_strategy.py`/`paper_strategy.py`/`live_strategy.py` 三份逻辑。
3. **信号/模型分层**：Nautilus Strategy 内 Market Data/指标 + Alpha（SMC 规则基线和 LightGBM/后续 TCN policy 输出）→ 独立 Portfolio/Risk → Execution order state machine；模型只输出方向/优先级/概率/expected_net_r，不能改 risk/cost/杠杆/并发/止损规则。
4. **V5 退出状态机（Bybit 无原生 OCO）**：
   - Entry：`POST_ONLY`/GTC LIMIT at `close - dir*0.20*ATR`，只允许 `t+1..t+3` pending；发生部分成交时按实际成交量建仓，不假设全部成交。
   - 入场成交后按实际 qty 配置：TP1 `LIMIT reduce_only` 30% at 1.5R（maker）；SL `STOP_MARKET reduce_only` 剩余数量 original SL；TP2 `MARKET reduce_only` 70% at 2.0R（taker）；不得在 TP1 后将 SL 移到 breakeven。
   - TP1 filled 且价格严格越过 TP1 未触 TP2：置 armed；首次回到 TP1 时挂/触发 fallback `STOP_MARKET reduce_only triggerPrice=TP1`，取消未成交的 TP1 限价剩余，平剩余 70%；若 TP1 partial/TP2/SL 并发，按状态机和 reduce-only 防止超平并清理残留订单。
   - TP1+TP2 同 bar/同 tick：TP1 maker 30% + TP2 market taker 70%（不要使用 V5 simulator 同 bar TP2 maker 的旧 bug）。
   - 状态流转：`IDLE→ENTRY_SUBMITTED→ENTRY_PARTIAL/FILLED→SL_ACTIVE/TP1_ACTIVE→TP1_PARTIAL/FILLED→TP2_SUBMITTED/TP1_FALLBACK_ARMED/TRIGGERED→POSITION_CLOSED→RECONCILED`；处理 REST timeout/reject、WS 断线重连、重复 fill 事件（ExecID 去重）、部分成交、cancel/fill race、重启恢复、exchange reconciliation；未对账不交易。
   - Gap 规则：SL stop-market 跳空按 adverse open 成交；TP1 fallback stop-market 跳空按 adverse open（不要用 TP1）；TP2 market 按市价流/1m/ticks 仿真；TP1 limit 未触价不成交、队列/部分成交需 1m/tick 模拟；全部行为写进 parity fixture。
5. **Funding settlement 账本**：
   - 使用 Nautilus v2 funding event / 账户调整（Bybit funding settlement 是账户余额调整，不是普通 OrderFilled；不要用 OrderFilled 重复扣）；记录每 symbol 实际 `funding_interval_hours`（不固定 8h）；每个事件读取当时仓位、mark price、rate、方向并按 `FundingCashflow = -direction * qty * mark_price * rate` 更新账户余额和权益曲线（long 正费率支付/负现金流，符号与账本统一）。
   - 不得在 Nautilus 账户调整之外再由 label/ledger 重复扣一次；最终 net PnL = realized+unrealized+fees+funding；缺失 funding/mark 事件 → `INVALID_COSTS/UNVERIFIABLE`。
   - labels 侧快速引擎可保留，但必须在固定场景与 Nautilus 对齐（见 parity 验收）；1m/真实事件最终成为验收依据。
6. **1m/Tick 成交仿真**：信号 15m；成交判断优先 1m Bar，再逐步接入 TradeTick/QuoteTick（有覆盖的区间）；资金费/mark price 用真实事件/1m mark；15m OHLC 仅用于信号和 fallback，不用于最终成交判定；L2 可后置。
7. **现有 `execution/bybit.py`**：冻结为 demo-only payload seam/legacy，不作为最终执行适配器；不在其上继续开发 WS/REST/state machine；Nautilus 2.x 官方 Bybit adapter 替代。

#### Parity 测试矩阵与可落地验收

新增（未来 `tests_nautilus/` 或 `scripts/nautilus_parity.py`，运行于 `.venvs/nautilus-v2`）：
1. **Env/DTO/instrument parity**：`parity_env.json` pin 版本；BTC/ETH/BNB `Instrument` spec 与 `risk/risk.py:BYBIT_SPECS`（tick/qty step/min qty/min notional/max/ fees/funding interval）逐字段一致；tick/step/minNotional rounding 用边界值（min qty、min notional、max qty、0.3/0.7 不可整除）测试。
2. **固定 OHLC fixture 逐腿 parity**（synthetic bars，关闭真实 tick 队列的影响）：long/short：
   - entry limit + no same-bar; TP1 limit maker 30%; TP2 market taker 70%; SL stop-market full remaining; fallback stop-market at TP1 after strict beyond + pullback; original SL 不动（TP1 后回落未到 SL/fallback 的行为）；same-bar SL+TP conservative SL first; same-bar TP1+TP2；gap open adverse SL/fallback; partial/minQty; boundary END_OF_WINDOW；timeout 0。
   - **验收**：leg count/exit reason 100% 一致；price 精确到 tick、qty 精确到 step；手续费/净 PnL 绝对误差 ≤1e-8 USDT（若 Nautilus 费率舍入有任何差异，必须在 policy 预注册规则并给出逐项归因；默认零容忍）。
3. **Funding settlement fixture**：固定 synthetic funding event 序列（含 per-symbol interval 非 8h 的合成用例、持仓跨越结算、部分平仓、TP1 后剩余 qty、entry/exit 边界）比较账户余额/权益曲线；逐事件 fee/funding 与 Nautilus 账户调整的差异 ≤1e-8 USDT；缺失事件必须使结果 INVALID。
4. **1m/15m 路径 parity**：用固定 1m 合成序列聚合为 15m 信号（或读取 1m 数据），比较 Python label/simulator vs Nautilus BacktestNode（1m bars + MarkPrice/Funding）：逐 round entry/exit px/qty/reason；1m 历史真实数据上报告差异归因（fill queue/partial/slippage/time precedence）；任何未解释差异 > 预注册容差（建议 ≤1 tick price、≤1 step qty、≤max(1e-6 USDT,1e-6*fee) 费用、0 trade/leg 数差异 for fixture；真实数据允许差异清单但不能有未解释项）→ 不可进入 Gate。
5. **Testkit 事件/状态机测试**：订单提交/部分成交/拒单/取消成交竞争/WS 断线重连/重启恢复/重复 ExecID/TP1 partial/fallback vs TP2 竞态；事件流可重放，重启后仓位/挂单恢复一致；100% 动作经过 Risk/订单状态机。
6. **Demo smoke**：Bybit Demo（独立 Demo 账户、只读/极小测试量，`SMC_E2E_DEMO=1`/等价闸门）验证同一 Strategy 的入场/TP1/TP2/fallback/SL/funding 对账；live 不开放；2.0.0rc12 不能用于真实资金。
7. **验收记录**：输出 `parity_report.json`（env hash、fixture id 列表、每条测试 pass/fail、差异项、容忍度、nautilus version/commit）+ root Gatekeeper 验证；没有 actual BacktestNode 运行结果不得写“parity passed”。

---

### 3.C ③ 锁定 Holdout（2026-12-25 .. 2027-12-24；root-owned approval 解锁）

#### 时间与边界字节级规格

- 采用 UTC：
  - `RESEARCH_END = 2026-12-25T00:00:00Z`（`research_end_ms = 1798070400000`? **以代码用 datetime 计算为准，不在配置里手写猜测 ms**；按 UTC parse）。
  - `HOLDOUT_START = 2026-12-25T00:00:00Z`
  - `HOLDOUT_END = 2027-12-25T00:00:00Z`（exclusive；覆盖用户所说 2026-12-25..2027-12-24 全天 365 天）。
  - current 数据：15m last close 2026-12-23 20:45 UTC；funding 12-24 16:00 UTC；当前都早于 holdout；但 **今天 2026-12-26 再有刷新就会产生 holdout 数据**，必须立刻冻结 research snapshot 并分流。
- **research 允许的数据**：
  - decision/feature 时间戳 `ts_ms < HOLDOUT_START`；
  - 任何标签/交易若 `entry_ts_ms < HOLDOUT_START` 但 `outcome_close_ms >= HOLDOUT_START` **不得进入 research 训练/评估**（截断并标 `crosses_holdout=True`）；research 回测 endpoint 也禁止在 holdout 内（`walkforward.end <= HOLDOUT_START`）；pipeline/config validate 强制；
  - research snapshot manifest 只记录 `< HOLDOUT_START` 文件/行；任何文件含 ≥HOLDOUT_START 时间戳 → reject。
- **holdout 允许的数据**：
  - 新采集的所有 ≥HOLDOUT_START 数据写入 root-only holdout vault；
  - holdout 评估只允许 `HOLDOUT_START <= signal_ts/entry_ts < HOLDOUT_END`，outcome 需成熟（`outcome_close_ms < HOLDOUT_END`? 边界外持仓按预先 policy：标记 invalid或 force close 且明确）；holdout 不得用于训练/特征缩放/阈值/网格/早停/选 seed；research 用户/Agent 不可读取 holdout 文件（OS 权限 + Gatekeeper 检查），一次只评一个冻结 candidate。
- **Holdout 内容**：data（1m/15m/mark/funding/tick 在窗口内）+ root-owned manifest/hashes；holdout vault 不放进 repo；备份单独 root 控制。

#### 权限与解锁流程（root-owned approval）

- `governance/holdout/v1/` owner `root:root`，目录 `0700`，文件 `0444/0600`；research/agent 用户 `da`（或专用 `smc-agent`）无读/写/执行权限；当前 `da` 属于 `sudo` 组，**必须先确保 Agent/研究进程没有可用 sudo**（专用无 sudo 用户/沙箱；root 审批密码或断开的 admin 会话只由人持有），否则 OS 权限可被绕过，root-owned 保证无效。
- **解锁状态**：`governance/state/holdout_unlock.json`（root:root 0600，只能 root Gatekeeper 写）：
```json
{
  "schema_version": "holdout_unlock/v1",
  "unlock_id": "HU-2027-...",
  "candidate_id": "...",
  "candidate_manifest_sha256": "...",
  "config_hash": "...",
  "policy_version": "v1",
  "policy_sha256": "...",
  "holdout_start_utc": "2026-12-25T00:00:00Z",
  "holdout_end_utc": "2027-12-25T00:00:00Z",
  "approved_by": "root/admin identity",
  "approved_utc": "...",
  "reason": "...",
  "single_use": true,
  "consumed_utc": null
}
```
可选附加 `approval_mac`（root-only key 在 `/etc` 或 root-only 文件，不入 repo/env；`da` 不可读），防止伪造 root 文件；最低要求 root ownership + Gatekeeper 验证 owner/mode/inode 并 atomic consume。
- 解锁流程：
  1. 候选冻结：candidate manifest 包含 code commit、policy hash、config hash、dataset research snapshot hash、model/feature/label schema hashes、all trial ledger；所有非 holdout 实验结束；root Gatekeeper 先验 `verify-candidate`。
  2. root/owner 人工审阅候选，执行 root-only `gatekeeper approve-holdout --candidate <id> --reason ...`；只有真实 root（`euid==0`）可写 approval。
  3. `gatekeeper holdout-eval --candidate <id>` 单次原子消费 approval；若 candidate hash/config/policy/holdout bounds 不匹配、已 consumed、expired、或无 approval 均拒；评估在 root 控制的隔离 runner（见 §3.D）执行；结果写入 root-owned `holdout_runs/<id>.json`；第二次调用拒绝。
  4. 记录访问尝试：research 用户读 holdout 权限失败是 OS 层；Gatekeeper 记录所有 unlock/eval/denied 事件；任何尝试伪造/绕过 → incident + candidate 永禁。
- **当前时点验收不可产生真实 holdout 指标**（窗口到 2027-12-24 才结束）：本轮只能做“流程/权限/合成 fixture 演练”；正式 holdout 结果必须等窗口后、用冻结候选一次评估；不得提前偷看部分 holdout 调参。

#### Holdout 验收标准

- `research` config 尝试 `walkforward.end >= HOLDOUT_START` 被 `validate_config` 拒绝；`load_bars(audit)` 读取含 ≥HOLDOUT_START 行的 research manifest → reject；交叉 boundary 标签被剔除/标 `crosses_holdout`；
- 文件系统负向测试（以 `da`/Agent 身份）：不可 `ls/read/write/chmod/delete` root-only holdout/policy/state；gatekeeper 写命令非 root 拒绝；
- approval 负向测试：无 approval、伪造/错 candidate、改 candidate manifest/config/policy、重复解锁、单次消费后重放、holdout 边界不匹配、过期 approval 全部拒绝；
- 正向测试（合成 vault）：root 生成 approval → 单次 holdout 演练通过 → 生成 root verdict，consumed 标记；第二次拒绝；证据链可 replay；
- `holdout_report` 只含一次冻结结果，research pipeline 不可读取/迭代（防止以 holdout 指标选模）。

---

### 3.D ④ 受保护目录 + 独立 Gatekeeper（root-owned immutable `governance/{policy/v1,gatekeeper.py,state}`）

#### 目录与权限设计

```
/home/da/iflow/rdagent-crypto-SMC/governance/        root:root 0555 (policy/script files 0444; state dir 0700)
├── policy/
│   └── v1/
│       ├── policy.yaml            # 唯一权威：冻结语义/风控/成本/Gate/Holdout/allowlist/环境/数据
│       ├── policy.sha256          # root 生成；Gatekeeper 启动时校验
│       ├── schemas/
│       │   ├── experiment_spec.schema.json
│       │   ├── candidate_manifest.schema.json
│       │   ├── evidence_event.schema.json
│       │   ├── gate_report.schema.json
│       │   └── holdout_approval.schema.json
│       └── README.md
├── gatekeeper.py                  # root:root 0444（入口，不导入候选代码）
├── lib/                           # root-owned pure verifier modules（stdlib + pyarrow/json/hash only）
│   ├── policy.py, verify_data.py, verify_trades.py, recompute_metrics.py,
│   ├── experiment_spec.py, evidence.py, holdout.py, registry_state.py, replay.py
├── state/                         # root:root 0700; Gatekeeper-only writes
│   ├── decisions.jsonl            # append-only hash-chain
│   ├── experiments.sqlite3        # trial/decision/approval ledger (或 append-only JSONL + SQLite)
│   ├── holdout_unlock.json
│   ├── approvals.jsonl
│   └── index.json
├── holdout/v1/                    # root:root 0700 (data vault/manifests; 仅 Gatekeeper/隔离 runner)
├── submissions/                   # 只接收已完成的候选包；root 复制/冻结为只读（da 不能篡改已提交内容）
├── registry/                      # root-owned immutable versions + root-managed ACTIVE/Champion pointer
└── reports/                       # root-owned Gatekeeper reports (世界只读)
```

- 实际执行：先建 root-owned 树，`chown -R root:root`、目录 `0555`/`0700`、文件 `0444`/`0600`；对 `policy/v1` 与 `gatekeeper.py` 可 `chattr +i`（维护审批时 root 临时解除，记录审计；注意 `chattr +i` 也阻止 root 正常编辑，必须有变更流程）。**前置安全条件**：Agent 运行账号不得拥有 sudo/无需密码 root；当前 `da` 在 `sudo` 组，若 Agent 以 `da` 且可 `sudo` 运行，root-owned 不成立（必须专用 unprivileged agent 用户/沙箱或用独立管理凭据；只在报告里声明“root-owned”但 `da` 仍可 sudo 是假实现）。
- Gatekeeper 安全边界：**root Gatekeeper 不 import/执行候选模型的任意 Python 代码、不 `pickle.load`、不 `eval`**。它用 root-owned 代码 + 只读数据/JSON/CSV/Parquet 重算；模型推理/回测（尤其 holdout）放到 root 控制的隔离 runner（专用无网络/无 sudo 用户或容器，只挂载只读 holdout 数据与 root 指定的允许代码快照，输出到受限 inbox），root Gatekeeper 验证输出哈希并复算；任何候选代码不得以 root 执行。Git repo 本身不作为不可变依据（`da` 可改工作区），以 root-owned snapshot/submission manifest 为准。

#### Policy v1 应包含的冻结字段（示例）

```yaml
policy_version: v1
schema_version: policy/v1
effective_utc: ...
universe: [BTCUSDT, ETHUSDT, BNBUSDT]       # exact; SOL/other rejected
venue: BYBIT
product: LINEAR
timeframe: 15m
frozen_strategy:
  ema_fast: 20; ema_slow: 50; ema_trend: 96
  atr_fast: 14; atr_slow: 50; atr_ratio_min: 0.45; atr_ratio_max: 2.0
  vol_sma: 20; vol_spike: 1.30; clv_threshold: 0.35; body_ratio_min: 0.30
  pullback_mult: 0.50; entry_offset_atr: 0.20
  sl_atr_mult: 1.5; sl_floor_pct: 0.005; tp1_r: 1.5; tp2_r: 2.0
  tp1_fraction: 0.30; tp1_fallback: true; breakeven_after_tp1: false
  max_pending_bars: 3; max_concurrent_positions: 3
  max_loss_streak: 3; cooldown_bars: 48
  risk_pct: 0.01; pool_margin: 0.90; leverage: 3.0
  min_score: {BTCUSDT: 60, ETHUSDT: 60, BNBUSDT: 60}
  max_belief_min: 0.50
frozen_costs:
  maker_fee_rate: 0.0002; taker_fee_rate: 0.00055
  taker_slippage_bps: 0.0   # sensitivity separate pre-registered L2 tests
  include_funding: true
  funding_semantics: event_ledger_v1  # per-symbol interval; mark price; fail-closed
research_knobs:                # ONLY these may be updated by ML/research
  u_max: {min: 0.15, max: 0.60}   # bounds pre-registered; grid in ExperimentSpec
  c_max: {min: 0.10, max: 0.60}
  allowed_selection: [inner_validation, purged_cv]  # NOT train
  forbidden: [min_score, max_belief_min, geometry, costs, risk, gates, holdout]
  # 若未来要放开 min_score 需新 policy_version，不隐含扩权
model_allowlist: lightgbm_meta_label | tcn | mlp ... (params/seed bounded)
windows:
  research_end_utc: 2026-12-25T00:00:00Z
  holdout_start_utc: 2026-12-25T00:00:00Z
  holdout_end_utc: 2027-12-25T00:00:00Z
  purge_bars: 4; embargo_bars: 4; label_max_hold_bars: 0
gates:
  L0: data/code integrity, causality, label maturity, funding event coverage, parity Nautilus
  L1: oos_min_trades, 5d block EV LCB >0, month cluster LCB >0, month_clusters >= 6, PF>=1.2, maxDD<=0.20, Sharpe>0, all stage OOS EV>0, funding_costs_valid
  L2: cost stress 0/2/5/10 bps, MC, per-symbol/per-regime, neighbor params
  L3: >=90d demo reconciliation
  L4: manual root/owner approval only; no auto promotion
registry:
  require_manual_activation: true
  immutable_versions: true
budget: {max_trials_per_experiment: ..., max_cpu_seconds: ..., max_model_bytes: ...}
```

- Gatekeeper 启动时重新计算 policy hash 并仅用 `policy/v1`；任何 config 与 policy 强冲突（包括 `baseline_id: custom` 改几何、`costs`、`risk`、`gates`、`min_score`、holdout/window 改变）→ REJECT/INVALID。
- `u_max/c_max` 允许在 policy 边界内漂移；但选择器必须是 `inner_validation` / purged CV，且所有 grid 点写入 ledger；`selection_split=train` 应被 policy validator 拒绝；默认 fallback 若被保留必须标 `UNVALIDATED_GATE` 且不产 B1/不晋级。

#### ExperimentSpec / Candidate / Evidence schema

- **ExperimentSpec**（RDAgent/人工只能提交此 JSON，不能直接改代码/policy）：
```json
{
  "schema_version": "experiment_spec/v1",
  "experiment_id": "EXP-...",
  "hypothesis": {"title": "...", "description": "..."},
  "universe": ["BTCUSDT","ETHUSDT","BNBUSDT"],
  "timeframe": "15m",
  "data_snapshot": {"id": "...", "manifest_sha256": "...", "research_end_utc": "2026-12-25T00:00:00Z"},
  "features": {"schema_id": "...", "names": ["..."], "new_plugin_allowed": true},
  "labels": {"schema": "v5_exits_net_r_v1", "tp1_fraction": 0.30, "include_funding": true},
  "model": {"family": "lightgbm_meta_label", "params": {}, "seeds": [0,1,2]},
  "knobs": {"u_max": [0.20, ...], "c_max": [0.15, ...], "selection": "inner_validation"},
  "protocol": {"fold_protocol": "rolling_18_3_3_v1", "purge_bars": 4, "embargo_bars": 4},
  "budget": {"max_trials": 30, "max_cpu_seconds": 3600},
  "requested_holdout": false,
  "code_commit": "...",
  "extra": {}
}
```
校验规则：schema 未知字段拒绝；symbols 恰为 3；timeframe 15m；禁止 `costs/risk/gates/holdout` 修改；features/model 只允许 policy allowlist；seeds ≥3 for scaling；duplicate spec hash 去重；budget 上限；`requested_holdout=true` 在 spec 阶段拒绝（只能走独立 approval 流程）；任何触及 holdout 时间/路径/参数的 spec → REJECT 并审计。
- **CandidateManifest**：`candidate_id`, `experiment_id`, `spec_sha256`, `code_commit`, `config_hash`, `policy_version/hash`, `dataset_snapshot_id/sha`, `feature_schema_hash`, `label_schema`, `fold_trials_sha`, `model_files:[{name,sha256,size}]`, `prediction_files`, `trades/legs/rounds` files hashes, `evidence_trace_id`, `created_utc`。Gatekeeper 检查文件真实哈希，不信任包内自称 metrics。
- **Evidence/Trace event（append-only，hash-chain）**：`event_id`, `ts_utc`, `actor`(`gatekeeper|collector|trainer|rdagent|human`), `kind`(`data_snapshot|experiment_spec|train|artifact|gate_check|holdout_unlock|holdout_eval|promotion|denial`), `cycle_id`, `experiment_id`, `spec_id`, `run_id`, `candidate_id`, `artifact_id`, `decision_id`, `trace_id`, `parent_event_id`, `payload_sha256`, `prev_event_hash`, `event_hash`。任何 cycle 可通过 ID 树回放（Audit Replay = 校验哈希/事件/重算指标，不重新训练；Re-execution = 重跑确定性命令）；缺失证据/hash 不匹配 → `UNVERIFIABLE`。
- **GateReport**：`verdict` ∈ {PASS,REJECT,ABSTAIN,UNVERIFIABLE}, `policy_version/hash`, `candidate_id`, `input_hashes`, `checks:[{level,id,value,threshold,pass,reason}]`, `recomputed_metrics`, `recompute_evidence`, `holdout:{accessed,unlock_id,consumed}`, `gatekeeper_version`, `decision_id`, `event_chain_tip`, `decided_utc`。Gatekeeper 写出后不可修改；Registry 只能由 root 将 PASS candidate 标为 candidate/Demo/Champion（Champion 仍需 L3 + 人工 root 审批）。

#### Gatekeeper 独立复算职责（禁止只读摘要）

1. 验证 policy/root ownership/mode；验证 config/candidate/spec hash 链；验证所有源数据 1m/15m/mark/funding/tick 文件 SHA 与 manifest，与 root-owned research/holdout snapshot 对应；拒绝 research 包含 holdout 数据。
2. 验证 config 合法：universe/venue/product/timeframe/frozen geometry/exit/risk/costs/risk/min_score/max_belief/gates 与 policy 完全一致；`u_max/c_max` 在 policy bounds；model/selection 参数在 allowlist；`selection_split` 不是 train；reject 任何试图修改 Gate/风控/成本/holdout/ExperimentSpec 的字段。
3. **从原始 trades/legs 重算**（不信任 `summary.json`/`gate_report.json`）：验证每条 trade/leg 的 timeframe、entry/exit 时间顺序、entry limit/TP1/TP2/SL/fallback 价格规则与数量 rounding、maker/taker 费率、funding 逐事件应用符号/数量/mark、权益曲线连续性；重算 trades/WR/gross/fees/funding/net EV/PF/maxDD/Sharpe/Calmar/bootstrap block5d/month-cluster LCB/per-symbol/per-exit attribution；与候选自报差异 → `UNVERIFIABLE`；任何 missing/partial/duplicate/out-of-order/unknown exit reason/trade outside data window → reject。
4. 验证因果/防泄漏：replay 特征在 probe 时间未来变异不变（复用 `tests/test_features.py` 方法，由 Gatekeeper 独立运行固定 probe）；label `outcome_close_ms <= cutoff - purge - embargo`；test/val/holdout 不参与选择；model threshold 只来自 val；u/c grid trials 全部在 ledger 且数量与 policy 一致；不完整 funding 标签不进入训练；检查 `features_complete` 缺失处理。
5. 验证 Gate L0–L4：按 policy 阈值；L1 必须满足（净 EV/5d block LCB/month cluster LCB/PF/maxDD/Sharpe/trade count/month clusters/funding valid/per-stage OOS EV）；L2 成本敏感性/鲁棒性；L3 90d Demo 证据；L4 人工批准；任何层级缺失直接 REJECT/ABSTAIN 不允许伪造/填默认值（例如 V5 `funding_coverage=None` → OK 这种 fail-open 明确禁止）。
6. 验证 registry/ledger：append-only；候选版本 immutable；ACTIVE/Champion 变更需 root 人工审批且写 decision event；所有失败/丢弃/手工编辑实验也记录；ledger 写入失败即 `UNVERIFIABLE`；重放校验 event hash chain。
7. Holdout：仅 root-owned approval 可触发一次；验证 candidate frozen hash/login 身份/无预读；执行隔离 runner 后验证输出 hash 和重算（同第 3 点）；holdout 结果不写回 research 可访问路径；research 反复尝试访问 hoidout 记录 incident。

#### Gatekeeper CLI 规格（待实施）

仅 root 可执行写命令（`euid==0` + 校验调用者/环境；非 root 返回非零）：
```
sudo ./governance/gatekeeper.py verify-policy --policy governance/policy/v1
sudo ./governance/gatekeeper.py validate-experiment --spec <spec.json> --policy governance/policy/v1
sudo ./governance/gatekeeper.py verify-candidate --submission <dir> --policy governance/policy/v1
sudo ./governance/gatekeeper.py evaluate --submission <dir> --policy governance/policy/v1 --out governance/reports/<decision>.json
sudo ./governance/gatekeeper.py approve-holdout --candidate <id> --config-hash ... --manifest-sha ... --reason ...   # root-only, interactive/out-of-band
sudo ./governance/gatekeeper.py holdout-eval --candidate <id> --policy governance/policy/v1      # single-use approval consume
sudo ./governance/gatekeeper.py promote --candidate <id> --stage demo|champion --approval <id> # manual root approval only
sudo ./governance/gatekeeper.py replay --decision-id <id> [--re-execute]                        # Audit Replay / re-execution
sudo ./governance/gatekeeper.py status --policy governance/policy/v1
```
只读查询可由普通用户通过 root-wrapper（如果需要）或 Gatekeeper 的只读副本完成；**不要给 `da` 直接写 `governance/state` 或 `registry/ACTIVE.json`**。

#### 验收标准（Governance/Gatekeeper）

- **权限验收**（用实际非特权账号执行，不能只在 unit mock）：`stat` owner=root、mode；非 root 对 policy/gatekeeper/state/holdout/registry 的 write/delete/chmod/holdout-read 全部 EACCES/EPERM；Agent 环境无 sudo；`chattr +i`（如启用）负向测试；root 通过审批流程可写。
- **独立复算验收**：制造篡改案例（改 summary 指标、改一条 leg 价格/fee/funding、少一条 trade、改 maxDD、改 gate 阈值、加 holdout 数据、改 config cost/risk/geometry、改 data hash）→ Gatekeeper 必须全部 `REJECT/UNVERIFIABLE` 并指出具体字段/文件；对已知正确 fixture 两次运行 verdict/hash 完全一致（deterministic）。
- **Fail-closed 验收**：funding 缺事件/缺 mark、feature NaN、label 未 mature、fold_stats 缺失、训练失败、候选 code hash 不匹配、ledger 缺失、manifest 缺失/损坏 → `INVALID/UNVERIFIABLE/REJECT`，绝不再回退到 SMC 基线或默认阈值。
- **Approval 验收**：无/伪造/错 candidate/改 hash/重复/过期/非 root 解锁 holdout 全部拒绝；正例单次执行并 consumed；所有 decision/unlock/denial 写入 hash-chain event log，可 `replay` 重建相同 verdict；Champion 无人工 root approval 不可变。
- **Policy 与契约验收**：旧 `.herd-e2e/E2E_CONTRACT.md` 不再被任何脚本引用；policy v1 包含 V5 退出/非冻结 u/c 边界/holdout/Gate L0–L4/数据合同；代码 `verify-policy` 通过；config validator 拒绝在 policy 外修改（含 `baseline_id: custom` 改几何、costs、risk、min_score、gates、holdout）。
- **当前阶段注意**：真实 holdout 指标尚不存在（窗口到 2027-12-24），只能做合成 vault 演练；不要伪造 holdout 结果，不要提前读取 12-25 后数据做研究。

---

## 4. 建议阶段顺序（依赖关系明确）

| 阶段 | 交付 | 依赖/验收 |
|---|---|---|
| **M0（立刻，最高优先）** | 冻结现有 research baseline（`SMC_v4@67c773d` + 现有 data snapshot 截止 2026-12-23/24）；建立 root-owned `governance/policy/v1` + `gatekeeper.py` 骨架 + holdout vault/边界 + `validate_config` 禁止 holdout；作废旧 `.herd-e2e/E2E_CONTRACT.md` 引用 | 先于任何未来数据采集/训练；验收：权限/负向测试、policy hash、holdout 边界单元测试；把 Agent 移出 sudo 能力 |
| **M1** | 1m kline + 1m mark-price + funding event/instrument metadata collector；1m→15m rollup audit；holdout routing；research snapshot 冻结 | 依赖 M0 边界；验收 §3.A 1–2、4–7；当前无 1m，必须从 Bybit V5 分页拉取 |
| **M2** | 修 P0 代码：fallback gap、timeout=0/boundary funding、funding 事件账本/per-symbol interval、gate_tuning 改 inner validation/purged CV、ledger 不吞异常、audit→load hash 绑定；保留现有 45 tests 并新增目标用例 | 可与 M1 并行；验收：fixtures + fail-closed + deterministic |
| **M3** | 新建 Python 3.14（或 3.13）`nautilus-v2` env，pin `nautilus_trader==2.0.0rc12`；导入 smoke；Testkit fixtures + Bybit official adapter；Python Strategy/订单状态机/exit/funding parity；`BacktestNode` 1m fixture 对照 | 依赖 M1 数据接口/M2 修正的语义；验收 §3.B 1–7；未过 parity 前不得称 Nautilus 语义通过 |
| **M4** | root Gatekeeper 独立复算（data/config/ExperimentSpec/candidate/metrics/gates/registry）；trial ledger/DSR/PBO 记录；Replay/evidence chain；将 `smc_e2e` 提交改走 Gatekeeper | 依赖 M0/M2；验收 §3.D；输出 root verdict；禁止 Gatekeeper 以 root 执行候选代码 |
| **M5** | Holdout approval 流 + 隔离 runner 合成演练；TradeTick/WS recent-trade collector + 1m tick fill simulation；等待 2027-12-25 后正式一次 holdout eval | 依赖 M1/M3/M4；验收 §3.C；不得提前偷看 |
| **M6** | 通过 Gatekeeper 的 ExperimentSpec 研究：模型改进（net_r/校准/第二模型）、Scaling Law 四轴×≥3 seeds（先实证 EV/Sharpe，不假定幂律）、RDAgent 仅离线提 spec（DeepSeek/BybitSMCScenario）；Demo L3 90天→人工 L4 | 最后阶段；依赖前序全部；任何 LLM/Agent 输出不能改 policy/gate/risk/holdout |

**不要颠倒的关键依赖**：M0 的 holdout/policy/Gatekeeper 必须先于未来数据采集（否则 12-25 后数据混入 research；现在已 12-26）；Nautilus parity 必须先于把标签/回测/实盘宣称为同一语义；RDAgent/Dreamer/Scaling 必须晚于 M4/M5。

---

## 5. 容易“假实现 / 过度工程 / hallucination”的点（审查清单）

### 5.1 假实现（必须用负向测试抓住）

1. **假 root-owned / 假 immutable**：目录 chmod 了但 owner 仍是 `da`；Agent 仍可 `sudo`（当前 `da` 在 `sudo` 组）；只有 `policy.yaml` 防写而 `gatekeeper.py`/`state`/`registry/ACTIVE.json` 可写；Gatekeeper 只读 `summary.json`/自称 gate report，不复算；Gatekeeper 直接 `import candidate`/`pickle.load` 以 root 运行；状态由候选 pipeline 自己写；`chattr +i` 后无维护流程/未记录变通。
2. **假 holdout**：把 holdout 当普通 `walkforward.end` 配置，Agent 可改；研究代码可读 holdout 文件；holdout 不在独立 root-only vault；approval 用环境变量/命令行布尔值/普通 JSON 可由 Agent 写；可重复评审或提前读取部分 holdout；不检查 candidate/config/policy hash；边界标签跨 holdout 未剔除；2026-12-25 以后新数据被刷新进 research lake。
3. **假 1m/Tick**：把 15m 重采样/插值当 1m；声称 Bybit `recent-trade` 能回溯 2021–2026；把 Binance/OKX/第三方数据标成 Bybit；伪造 `taker_buy_volume`（Bybit kline 无此字段）；用现有 2024 Q1 `nautilus_crypto_pipeline` 4 个包冒充全量 3 symbol/5 年；tick collector 只跑静态 fixture 不验证真实 archive/WS 断线/去重；1m→15m rollup 没实际全量对比。
4. **假 Nautilus parity**：只比公式/静态 payload 不运行 `BacktestNode`/Testkit；用 Python simulator 和自己对比；把旧 1.221 live 或 PDF 文档类名直接写进 v2，没验证实际 `2.0.0rc12` 导入；忽略 Bybit 无 OCO/部分成交/拒单/重启，假定 bracket 原子；funding 既记 OrderFilled 又在 label 里再扣；跳过 partial/gap；把 rc12 RC 宣称为可上实盘；用 `--pre` 浮动版本；未建独立 Python 3.13/3.14 env 就宣称完成。
5. **假门控/假指标**：把 train 本窗选出的 u/c 称为“验证选出的参数”；只报最优 seed/最优窗口；不记录失败/丢弃/手工编辑实验；无合资格 gate 时默认回退 `(0.30,0.30)` 仍让 B1 晋级；用 30 天桶冒充 calendar month；用 5-trade block 冒充 5-day block；缺失数据/指标默认 0/OK；ledger 异常吞掉；把旧 exits/旧 gate 的实测数复用到新版本；用 `tests 45 pass` 代替 Nautilus/1m/Gatekeeper/holdout 验收。
6. **假 V5 移植**：直接抄 V5 `ml/evaluate.py` 训练失败回退原生 SMC、`ml/gates.py` funding None→OK、`ml/dataset.py` 忽略 `funding_complete`、`port_strategy.py` 96-bar timeout/TP2 maker、`simulator.py` fallback/TP2 无 gap；这些是 PDF 明确点名的 fail-open/语义不一致。

### 5.2 过度工程（先不做）

- DreamerV3/RSSM/PPO/TorchRL/World Model、L2 OrderBook 全量历史、多智能体/LLM 日常循环、MLflow/Prometheus/Grafana/Langfuse 重型监控、Kubernetes/复杂 Docker 编排、完整多交易所 adapter、自定义 REST+WS 执行客户端重建——都不属于 M0–M4 的前置条件，反而会稀释正确性。
- 不要为了 Scaling Law 预先拉多市场/多资产/A股；只用 BTC / BTC+ETH / BTC+ETH+BNB，模型/数据/计算轴≥3 seeds；先验证净 EV/手续费后表现，不预设 Sharpe/EV 幂律。
- 不要一开始就做大型复杂 ExperimentSpec DSL/多租户平台；v1 只需 JSON schema + 固定 allowlist + root Gatekeeper 独立验证。
- 不要同时升级 Nautilus 1.x→2.x 和重构策略/数据/模型；先独立 v2 env + parity，旧 live 不动（PDF 坑 #10）。

### 5.3 事实/幻觉风险清单（必须写进注释/报告核对）

- **Bybit API**：kline 可回补历史 1m；recent-trade 仅最近成交，不能深分页历史；Bybit kline 无 taker_buy_volume；funding interval 非固定 8h（按 symbol/metadata/事件；SOL 历史有 2h 变动）；Bybit 无原生 OCO/bracket；funding settlement 非 OrderFilled；mark price 需单独 mark-price-kline/事件；实际字段/limit 以 raw 响应与 API 文档为准，不靠记忆编造。
- **Nautilus 2.x**：2.0.0rc12 是 release candidate；Python 3.13/3.14（PDF 提到 3.13–3.15）；wheel tag/glibc 需安装前验证；Bybit adapter/BacktestNode/ParquetDataCatalog/Testkit 的精确类/模块名以安装版本为准；不要引用旧 1.221 API 或未经检查的文档路径；旧 `.venvs/nautilus-v2` 目前为空。
- **数据/结果**：当前 lake 没有 1m/tick/mark 全量；现有 `nautilus_crypto_pipeline` 只有 2024 Q1 1m releases（BTC/ETH/SOL）且不是本工作流统一湖；最新 67c773d 实测为 B0 9,809 笔净 −97,938.85 / B1 1,845 笔净 −60,470.98，REJECT（来自 `reports/e2e/bybit_v1_v5/summary.json`）；`bybit_v4_logrun_v5` candidate envelope 106,419 ≠ docs 88,704；旧 `reports/e2e/bybit_v1`/`bybit_v4_logrun` 是旧 exits 产物；V5 README 的 `funding starts 2025-09-10` 已过期（实际 funding 5,490 行自 2021-12-21；V5 最新代码已加 full-history window/backfill，但 README/docs 未同步）。
- **契约/测试**：`.herd-e2e/E2E_CONTRACT.md` 过期；45 tests 只覆盖合成 smc_e2e 逻辑（无 Nautilus、无 1m/Tick、无 root Gatekeeper、无 holdout 权限、无真实 funding event/mark）；不要把 unit test 通过等同生产/治理验收。
- **当前权限**：`da` 在 `sudo` 组；在未做专用无 sudo 研究用户/沙箱和负向权限测试前，不能声称 root-owned 保护生效；本机 `governance` 目录尚不存在。

---

## 6. 本轮只读验证记录

- 读取/核对：`SMC_v4@67c773d` 的 `config.py`、`gate_tuning.py`、`features/{smc,panel}.py`、`labels/triple_barrier.py`、`backtest/{simulator,metrics}.py`、`evaluation/walkforward.py`、`data/bybit.py`、`models/{meta_label,registry}.py`、`execution/bybit.py`、`risk/engine.py`、`pipeline/e2e.py`、`tests/`、`configs/e2e_bybit.yaml`、`docs/E2E_*.md`、`reports/e2e/*/summary.json` 与 `ledger.jsonl`；`.herd-e2e/E2E_CONTRACT.md` 时间/内容；`id`/环境/数据湖路径/1m releases 路径。
- 静态确认：`.herd-e2e/E2E_CONTRACT.md` 仍是旧 50%+breakeven 契约；`gate_tuning` 默认 `selection_split=train`；`TP1_FALLBACK` 缺 gap；funding 8h count/close 代理；ledger `except: pass`；reports 实测 B0/B1 均 REJECT 且 v4_logrun candidate envelope 106,419；governance 不存在；`.venvs/nautilus-v2` 为空；lakes 无 1m/tick（现有 1m releases 仅 2024 Q1 BTC/ETH/SOL）。
- 读取 `/tmp/smc_v5_auto@299e13d` 最新文档/代码差异：`87462b2` 新增 `ml/windows_full.py`/`backfill_funding.py`/sync 更新；确认 V5 仍存在 `ml/evaluate.py:449-463` fallback、`ml/gates.py:133-138` funding None OK、`ml/dataset.py:81` 未过滤 funding_complete、`bybit_lab/smc/simulator.py:359,420-428` TP2/fallback 差异、`port_strategy.py:52,356,375` 旧 semantics、`sync_bybit_ohlcv.py:42-51` SOL/15m/8h 固定。
- 未运行训练/回测/网络采集，未修改任何 repo/governance 文件；45 tests pass 为用户给定背景，本轮未重跑。
