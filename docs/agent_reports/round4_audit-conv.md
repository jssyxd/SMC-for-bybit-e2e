# Round 4 审计报告 — `audit-conv`

审计日期：2026-12-26（UTC 基准）
审计对象：`SMC_v4` branch `e2e-bybit` @ `67c773d`；参考 `SMC_v5_for_BYBIT` @ `299e13d` (`/tmp/smc_v5_auto`)；PDF 提取 `/tmp/e2e_scaling_law.txt`；现有报告/配置/数据湖。
范围：**只读审计**；未修改代码、数据、配置文件、governance 目录；唯一修改为本报告文件。

---

## 0. 结论摘要

1. **当前主线已按 V5 退出语义和 `u_max/c_max` 非冻结改造，基本方向正确**：45 个测试函数静态存在；`config.validate_config` 已禁止 `walkforward.step_months != test_months`；`data_audit` 已记录文件 sha256；`gate_tuning` 确实只在训练窗口/成熟标签上选 `(u_max,c_max)`；`simulator` 与 `labels` 已修正同 bar TP1+TP2 的 TP2 maker/taker 问题，V5 退出（TP1 maker 30%、TP2 market 70%、SL market、TP1 fallback、原 SL 不动）在两条路径都可见。
2. **报告中的最新结果仍是 REJECT，且不能误读为“新架构已通过”**：`reports/e2e/bybit_v1_v5` 与 `bybit_v4_logrun_v5` 的 B0 均为 9,809 笔、WR 40.03%、净 −97,938.85、PF 0.916、maxDD 98.25%；B1 1,845 笔、WR 39.67%、净 −60,470.98、EV −32.78、PF 0.923、maxDD 71.47%，7 项 gate 失败。`gate_tuning` 390 行中 216 行 eligible，但**所有 13 个 fold 选出的 `gate_selection_objective`（`net_lcb`）都是负数**（例如 fold 0 −0.0811、fold 1 −0.0943、fold 12 −0.0625），仍然是“在负期望里选最不差”，不是正门控证据。报告表头仍写 “B0 frozen SMC v4”，但实际 B0 使用了 per-fold 动态 gate，属**文档失真**。
3. **最大的新风险集中在 `u_max/c_max` 动态化后的多重检验与口径**：390 个 grid 行（6×5×13），216 个 eligible；`gate_tuning.select_gate_params` 用逐笔 `net_r` 的 `mean - 1.96*std/sqrt(n)`，把重叠、跨资产、同 bar 相邻候选当独立样本，min_trades 仅 20；没有 DSR/PBO、没有月/时间聚类、没有嵌套 validation；`gate_tuning.csv` 和 `reports/e2e/ledger.jsonl`（只有 5 行、可写）不足以支撑多重检验审计。必须加入试验账本、DSR/PBO 或等价的预注册/校正规则。
4. **防泄漏还存在的实质缺口**：`pipeline.prepare_panel` / `load_universe_bars` 没有按 `walkforward.end` 或研究截止日裁剪；`factor_eval.compute_factor_ic` 用全样本未来 `close[t+16]/close[t]-1`；一旦 2027 holdout 数据进入同一 data root，正常研究运行就会读取、打标签、算 IC，甚至在 artifacts 中暴露 holdout 信息。`panel` 仍将缺失 funding 特征 `fillna(0.0)`、缺失特征 `fillna(0.0)`；HTF（4h 止于 2026-12-22 12:00，15m 止于 2026-12-23 20:45）尾部用 `merge_asof` 无限延续旧值，仅靠 `features_complete` 不能证明真实数据完整。
5. **`root-owned + chattr +i` 在当前 `/home/da/iflow` 上无法构成所声称的安全边界**：`/home/da/iflow` 是 **CIFS/smb2**，挂载参数含 `forceuid,forcegid,uid=1000,gid=1000,username=admin`，所有文件呈现为 `da:da`；目录 `lsattr` 返回 `Operation not supported`。更关键的是当前用户 `da` 属于 sudo 组，`sudo -n -l` 显示 `(ALL : ALL) NOPASSWD: ALL`，`sudo -n id` 可直接得到 `uid=0(root)`。因此 root-owned+immutable 只能防普通未授权写/误操作，**不能防同用户 `sudo`、SMB admin、root/CAP_LINUX_IMMUTABLE、挂载重绑和供应链代码**。必须把 Gatekeeper 放到本地文件系统 + 独立 OS 用户/去 sudo，或明确将其定位为“可信研究审计”而非对抗性安全边界。
6. **Holdout**：建议的 `2026-12-25 .. 2027-12-24` 是**未来窗口**，在审计时本地数据只到 15m 2026-12-23 20:45 UTC、1h 2026-12-22 15:00、4h 2026-12-22 12:00、funding 2026-12-24 16:00，因此目前未被已落盘数据覆盖，适合作为 Prospective holdout；**历史任何窗口（2022–2026）都已在旧 58 个月研究和当前 13 折/多分支/因子/参数搜索中使用，不能改称新 holdout**。需锁定数据路径/解密权限/一次性评估/预先注册。
7. **数据可获取性**：本地 `v2_parquet_lake` 只有 Bybit 15m/30m/1h/4h + funding（BTC/ETH/BNB 各 5,490 条 funding），**没有 1m、TradeTick、QuoteTick、L2、MarkPrice**；`/opt/smc-v5-data` 在本机不存在。V5 参考的 `cryptohft_ingest.py` 依赖第三方 API key，默认仅保留 `keep_days=2.0`、raw 上限 300 MB、下载上限 1.15 GB；不能作为 2021–2026 全量 tick/L2 历史方案。1m OHLCV 5 年约 2.63M 行/品种、3 品种约 7.9M 行（粗估 0.2–0.5 GB Parquet 级，取决于列/压缩），可由 Bybit 公共 kline 分页补齐，但 TradeTick/L2 需要另行购买/采样，量级和成本高得多；当前 VPS 仅 874 MB 可用磁盘，不能承载全量 tick/L2。
8. **NautilusTrader 2.x parity 尚未完成**：PDF 说最新 2.x 为 `2.0.0rc11`（2026-12-14），但到 2026-12-26 官方已发布 `2.0.0rc12`（[GitHub release](https://github.com/nautechsystems/nautilus_trader/releases/tag/v2.0.0rc12)）；最新 1.x 稳定版仍是 `1.231.0`。当前 SMC_v4 环境没有安装 `nautilus_trader`，V5 参考 `requirements.txt` 仍 pin `1.221.0`；`SMC_v4/smc_e2e/execution/bybit.py` 是自写 REST/dry-run 适配器，不是 Nautilus parity。PDF 中 “2.x 原生 funding settlement / BacktestNode 作为最终裁判” 方向成立，但在真实安装、Bybit 适配器、订单状态机、1m/tick 数据和逐笔 parity 测试完成前，**不能把现有 15m bar simulator 结果称为 Nautilus 结果**。

---

## 1. PDF 8 轮讨论的校准与可疑断言审计

### 1.1 版本、依赖与“最新”断言

| PDF 断言 | 事实核验（本轮只读） | 结论/要求 |
|---|---|---|
| 最新 2.x 是 `2.0.0rc11`（2026-12-14），最新稳定版 `1.231.0` | `docs/E2E_ARCHITECTURE.md:195` 已记录 `2.0.0rc12`；官方 release 页面显示 `2.0.0rc12` 发布于 2026-12-26 06:16 UTC；`1.231.0` 仍为 1.x stable | PDF 的 “rc11 是当前最新” **已过时**。选择版本时请明确 pin：`2.0.0rc12`（当前 latest）或 rc11（说明理由），并锁定 wheel hash；RC 不建议用于真实资金。 |
| v2 wheel 支持 Python 3.13–3.15；需独立 venv；不要覆盖旧环境 | 方向正确。当前本机 `rdagent` 环境没有 `nautilus_trader`；V5 `/tmp/smc_v5_auto/requirements.txt` pin `nautilus_trader==1.221.0`；SMC_v4 README 历史段仍写 1.221/1.219 | 必须独立 Python 3.13+ 环境；不能用同一 venv 同时承载 1.221 和 2.x；当前 README 的历史版本与 E2E 2.x 架构必须标明“legacy archive”。 |
| v2 是 API 迁移，不只是版本号（`TradingNode→LiveNode`、`BacktestNode`/`BacktestEngine` 路径、配置类变化） | 与 PDF 自己列出的官方迁移表一致；未在本机安装 1/2 版本做实际 import | 迁移验收必须包含 import、BacktestNode、Bybit adapter、Testkit 运行证据；“能 import” **不等于**迁移完成。 |
| 2.x 回测原生支持 Backtest Funding Settlement | 方向与官方文档一致（`FundingRateUpdate` / 模拟交易所 funding settlement 概念）；但当前未安装/未验证 2.x，且 `SMC_v4` 协议仍是 15m 自建 simulator | 必须用锁定 rc 版本在小型 Bybit 真实 funding 样本上实测账户余额/权益变化；不能只凭 latest 文档写实现。注意训练标签与最终回测不要重复扣 funding。 |
| Nautilus 作为唯一交易/回测权威，RDAgent 不能修改 Gate/风险/holdout | 作为目标是正确的。但当前 `SMC_v4` 仍使用自建 `SMCv4Backtester`（`smc_e2e/backtest/simulator.py`），且没有 governance/Gatekeeper 目录 | 这是**目标架构**，不是当前已实现事实。先完成 parity，再迁移最终评估权威；RDAgent 权限必须由 OS/文件系统/CI 强制，而不是 prompt 承诺。 |
| Nautech 组织仅 5 个仓库、`nautilus_agents` 0.2.0 early alpha 且只有 `ReducePosition` | 此前外部核验确认主仓库/engineering/agents/ibapi 存在；0.2.0 / `ReducePosition` 细节未本轮重新联网逐项确认 | 不要将 `nautilus_agents` 列为 P0 依赖；PDF 自己也建议只作未来风险减仓 SDK；不要把它当 RDAgent 替代品。 |
| TorchTrade：1,065 commits、431 stars、MIT、PPO/DQN/IQL/GRPO/DSAC/CTRL、Python 3.11+、多周期 | 上一轮已读取 GitHub 页面/README，基本证实 commit/star/算法/许可；`Model-Based RL` 是框架级宣称/WIP，README 没有完整可直接跑的 Dreamer 交易策略；HF “37 个公开数据集” 未在仓库/HF 清单中逐项证实 | 不要引用 “37” 作为事实；不要把 TorchTrade 当生产执行语义权威；如使用，固定 commit + 许可证 + 依赖锁，只做离线研究对照。 |
| Financial Economics Scaling Laws 可直接研究 scaling 并产出“最佳成本效益模型” | 项目/论文存在，但金融预测 loss scaling 不等于交易 EV/PF/Sharpe scaling；PDF 后面自己也正确提醒不能假设 EV 幂律 | 删除/降级 “自动发现最佳成本效益模型” 的承诺。只把 loss scaling 作为假设检验；交易指标必须报告经验曲线、置信区间、全试验账本。 |
| RDAgent 使用 DeepSeek 时模型名已到 `deepseek-flash`/`deepseek-v4-pro`，RDAgent 示例仍 `deepseek-chat` | DeepSeek 当前模型名会变化；不能硬编码；PDF 自己也建议做 LiteLLM 兼容性测试 | 把模型名放配置并记录 `/models` 返回、调用日志、成本；不要以 PDF 文本作为 API 合同。RDAgent 的 DeepSeek 支持是实验性，需单独验证 JSON/工具调用。 |
| RDAgent 多数场景需要 Docker；Python 3.10/3.11 | 与 RDAgent 官方文档方向一致；当前本机未验证 RDAgent 安装 | 用独立容器/独立环境运行 RDAgent；不让它进入交易进程；研究/执行/算力/治理平面分离。 |

### 1.2 Scaling Law：PDF 的内部矛盾

PDF 前几轮先提出“把 Transformer 从 10M 参数扩到 1B”“Fin_Econ 可自动找最佳成本效益模型”，后几轮又明确：

- LLM loss 可近似幂律；
- **交易 EV、PF、Sharpe、MaxDD 不能提前假设同幂律**（PDF 约 line 979、3356）；
- 至少 3 seeds、预注册矩阵、保存全部失败结果；
- holdout 不能用于 scaling 选型（PDF line 1950、2905、3305）。

审计结论：
- PDF 后期校准是正确且应采纳的，早期“自动最佳模型”措辞应被视为营销性/待验证承诺，**不应进入验收标准**。
- 当前 `SMC_v4` 尚无 scaling 实现；参考 V5 的 `scripts/e2e_cycle.py:367` 仍默认 seeds `[0,1]`（2 个），不满足 PDF 的 ≥3 seeds；V5 `ml/scaling.py` 也不是最终权威。
- 数据/模型/算力/上下文/资产轴必须先固定一个轴、控制其他轴；数据量轴用时间前缀会产生行情 regime 混淆，必须用时间外验证与多窗口；必须报告 seed 方差、训练成本、全部配置；不能用 OOS 结果挑选 “最优成本效益” 模型。
- 对当前 3 品种 15m、约 5 年、有效样本有限、已有严格协议 OOS 仍为负的环境，容量扩大的先验不是“会改善净 EV”；必须先做数据/执行/成本与基线验证，Scaling 排在 Nautilus parity 和 holdout 之后。

### 1.3 1m/Tick 与 15m OHLCV 的可实现性

PDF 正确指出 15m OHLCV 无法判断同 bar 内 SL/TP 顺序、盘口流动性与排队成交；它建议 1m → TradeTick/QuoteTick → L2 渐进。需要补充 PDF 未充分量化的现实约束：

- 本地实际数据：`/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/bybit_perpetuals` 只有 `15m/30m/1h/4h`；`funding_rate_bybit` 有 3 品种 5,490 条（8h，2021-12-21 00:00 至 2026-12-24 16:00）。**没有 1m、tick、L2、mark price、index price、instrument metadata 文件**。
- `/opt/smc-v5-data` 在本机不存在；V5 `autoresearch/data_lake/cryptohft_ingest.py:678-688` 默认 `--keep-days 2.0`、`--keep-max-bytes 300_000_000`、`--max-bytes 1_150_000_000`，默认只规划最近 `release_hours=48` 的 orderbook/trades 和最近 `extended_days=2` 的 mark_price/OI/liquidations。它是**滚动近期微结构采集器**，不是 5 年 tick/L2 回补器；需要 API key，策略路径含 `/opt/smc-v5-data/.cryptohftdata_key`。
- V5 文档 `docs/E2E_ARCHITECTURE.md:34` 记录 VPS **1 vCPU / ~967 MB RAM / 874 MB free disk**；本地 `/tmp` 是 tmpfs，`/home` 是 btrfs 本地，但 workspace 在 CIFS。把多年 tick/L2 放在 VPS 或 `iflow` CIFS 都不现实。
- 1m OHLCV 估算：5 年约 `1,829 天 × 1,440 ≈ 2.63M bars/symbol`，3 品种约 `7.9M` 行；8 列 parquet 压缩后约 0.2–0.5 GB（粗估，取决于列、字典编码与压缩），Bybit V5 kline 每页 1000 条则约 `2,634 pages/symbol`、`7,902 pages` 总量（约十几至几十分钟，取决于公开 API 限速，且要验证历史可用深度）。这是**可补齐**的。
- 1m bar 仍不能还原盘口排队/微观成交；TradeTick/QuoteTick/L2 5 年全历史通常是几十 GB–数百 GB/TB 量级（按品种/交易所/更新频率变化很大，必须实测而非承诺），且可能需要商业数据许可；可行路径是近期窗口（holdout/90d Demo 或 1–7 天 pilot）采样采集，再决定是否扩容，不能先宣称 “拿 HuggingFace 1m 数据就等于 L2/tick”。
- 当前 15m 12 折/逐笔结果只能用保守 bar 规则；报告已诚实写明 `no NautilusTrader on this host` / `no L2/ticks`（`reports/e2e/bybit_v1_v5/report.md:104`，`docs/E2E_ARCHITECTURE.md:190-196`）。在所有 parity/1m 测试未完成前，不能称 “live-equivalent fill” 或 “exact TP1 fallback ordering”。

### 1.4 RDAgent 权限 / 观测证据链的校准

PDF 的后半部分设计正确，但需要把它从“建议”提升为可执行安全边界：

- **研究平面**：RDAgent 只生成 `ExperimentSpec`（白名单 schema），不能写 Gate/风控/成本/holdout/Registry/live；可修改目录仅限研究插件/模型代码；提交前校验 symbols/timeframe/feature schema/data boundary/cost/risk/holdout/trial budget。
- **当前状态**：SMC_v4 无 `governance/`，无独立 Gatekeeper，无 ExperimentSpec schema；`reports/e2e/ledger.jsonl` 只有 5 行且位于可写工作区；`SMC_v4/smc_e2e` 可被同用户编辑；`README`/`docs` 与配置可被编辑；`da` 可 `sudo`。
- **观测/证据链**：PDF 提出 5 层可观测性是正确的。当前 artifacts 只有 `summary.json`/`report.md`/`manifest.json` 文件 hash，没有统一 Trace/Span、工具调用真实执行证据、Kaggle job/dataset version 关联、append-only 事件账本、Replay/Re-execution 区分、holdout access 计数，也没有独立验证“Kaggle COMPLETE ≠ 模型可信”。需要按 PDF M0 证据链先实现再谈 RDAgent 自动循环。
- **PDF 自身也要被审计**：它是架构建议文本，不是运行证据。其关于 Nautilus rc11、TorchTrade 数据集数量、自动最佳 scaling 模型等必须标记为过时/未证实/营销性；不能把 PDF 作为 Gate 标准来源。Gate 标准只能来自受保护的 governance policy/v1 + 人工批准。

---

## 2. 当前 `SMC_v4 @ 67c773d` 代码审计（防泄漏/过拟合/Gate fail-closed）

### 2.1 已确认的正常项（但需保持测试）

- `smc_e2e/config.py:307-430` 增加了 `validate_config`：三品种固定、venue/product/timeframe 固定、instrument id、成本非负、冻结几何（`tp1_fraction=0.30`, `tp1_fallback=True`）、`walkforward.step_months == test_months`（`:405-406`）、模型/风控/门禁参数范围。
- `smc_e2e/data/bybit.py:227-303` 的 `_audit_bars` / `_audit_funding` 现已计算 sha256；`load_bars` 在排序前验证原始顺序（`:165-167`）；`validate_bars` 检查 finite quote_volume（`:114-119`）；`validate_funding` 检查单调、重复、非有限、interval 网格（`:122-142`）。
- `smc_e2e/labels/triple_barrier.py` 与 `backtest/simulator.py` 都采用 V5 退出；同 bar TP1+TP2 当前 simulator 在 `simulator.py:382-383` 为 TP1 maker + TP2 taker，labels 在 `triple_barrier.py:229-230` 为 TP2 taker；TP1 fallback 与原 SL 不再上移（simulator `:403-430`，labels `:239-265`）；`tests/test_labels_simulator.py` 中有对应 V5 测试。
- 训练/验证数据 mask：`pipeline.py:436-446` 使用 `matured_mask` 截止 `train_end - (purge+embargo)`，`base_ok = filled & valid & feat_ok & funding_ok`；`val_sufficient=False` 时不再发布/使用模型（`:489-493`）；`gate_verdict` 在 `fold_stats is None` 时对 `positive_fold_ratio` / `funding_complete` fail-closed（`metrics.py:244-263`）。
- `tests` 静态存在 45 个 `def test_` 函数（`tests/*.py`），`CHANGELOG.md`/`README`/runbook 声称 `45 passed`；本轮为只读审计，**未重新运行 pytest**，因此“45 passed”是仓库报告事实，不是本轮新验证。

### 2.2 P0：`u_max/c_max` 选择与多重检验

1. **30×13=390 次 grid 搜索没有多重检验校正，且用 i.i.d. 口径评价重叠交易**
   - 配置 `configs/e2e_bybit.yaml:109-118`：`u_max_grid` 6 个 × `c_max_grid` 5 个 = 30；13 folds → `reports/e2e/bybit_v1_v5/gate_tuning.csv` 390 行，216 行 `eligible=true`。
   - `smc_e2e/gate_tuning.py:36-49,52-147`：`net_lcb = mean(net_r) - 1.96 * std(net_r)/sqrt(n)`；`min_trades` 默认 20；没有月/时间聚类、没有 label overlap 去重/权重、没有 DSR/PBO、没有 White's Reality Check/多重比较校正。
   - `net_r` 的候选来自同一品种、相邻 bar、同一段行情，彼此高度相关；把每笔当独立样本会低估标准误、夸大 `net_lcb`。选中参数同时用于训练 LightGBM（`pipeline.py:469-471`），虽然只使用训练窗口，但 gate 选择与模型拟合共用同一训练折，没有嵌套独立评估，选择偏差会进入模型拟合。
   - **实际结果已经显示问题**：13 fold 的 `gate_selection_objective` 全为负（fold 0 = −0.0811、fold 1 = −0.0943、fold 12 = −0.0625 等），但所有 fold 仍记录 `reason="selected"`；没有“训练 LCB 必须 > 0，否则 abstain/fallback”的约束。这个“selected”只代表在负值中最大，不是有效门控。Gate/报告不能把它描述为已选出有效 gate。
2. **`gate_tuning.selection_split` 允许 `validation`，会与 threshold 选择重复使用 validation**
   - `config.py:175,373-376` 允许 `train` 或 `validation`；`pipeline.py:449-450` 若选 validation，则 gate 在该 fold 的 validation 上选；随后 `pipeline.py:482-493` 又用同一 validation 选 LightGBM threshold。同一验证集同时选择 gate 和 threshold，形成双重选择偏差。若保留该选项，必须改为嵌套 inner split 或禁止用于正式评估。
3. **Gate 选择目标没有与基线比较，也没有稳定性/邻域稳健性**
   - `gate_tuning.py:131-134` 只按 `(objective, -u, -c, trades)` 取最大；没有要求所选 gate 优于同一 fold 的默认 gate、相邻 grid 点方向一致、子样本（按 symbol/年份）稳定，也没有 PBO/CSCV。建议至少：预注册 grid → 嵌套 train/val 划分 → 在 validation 计算月度聚类 LCB 与 DSR/PBO → 仅当校正后 LCB > 0 且样本/子样本满足约束才允许进入 OOS；否则 abstain。
4. **`gate_tuning.min_trades=20`、`lcb_z=1.96` 与阈值网格 7×13=91 次共同构成额外选择空间**
   - `model.threshold_grid` 7 个（`configs/e2e_bybit.yaml:103`），每 fold 选一次；`reports/e2e` 共 13 folds。加上 gate 390 行，若再加模型超参数/Scaling，必须把所有试验写入 ledger 并做 DSR/PBO；当前 `reports/e2e/ledger.jsonl` 只有 5 行且只保存最终指标，不保存每次 grid 试验数、seed、trial id、代码 commit、data hash。
5. **两个 baseline 文件结果完全相同易误读**
   - `reports/e2e/bybit_v1_v5` 与 `bybit_v4_logrun_v5` 的 B0/B1 指标完全相同（两者 `gate_tuning` 都选择同一网格/结果；`docs/E2E_ARCHITECTURE.md:160-164` 已说明）。但 `report.md:37` 仍写 “B0 frozen SMC v4”；且 `baseline_id` 在动态 gate 模式下只是 provenance，不是实际冻结 baseline。报告/README 必须统一称 “B0 SMC with per-fold tuned gate”，并明确两个 run 不是独立样本；否则会形成虚假的“两个 baseline 都失败”印象。

### 2.3 P0：数据/特征/标签的未来信息与 holdout 隔离

1. **整库加载 + 全样本 factor IC，可能读入未来 holdout**
   - `pipeline.prepare_panel`（`pipeline/e2e.py:85-91`）调用 `load_universe_bars(cfg)` 读取整个 `data.root`，没有按 `walkforward.start/end` 或 `research_end` 裁剪。`build_panel` 对整库计算 HTF/滚动特征；`build_candidates` 生成整库候选；`build_trade_labels` 对整库候选计算未来标签（`pipeline.py:344-347`）。
   - `features/factor_eval.py:39-106` 对整段 panel 计算 `forward return close[t+h]/close[t]-1`（`h=16`），`pipeline.py:341-342` 在每次运行都写 `factor_ic.csv`。它虽标注“diagnostic only”，但报告/README 仍写 “factor IC screen”；如果未来 holdout 数据放进同一 `data.root`，正常研究 run 就会在 `factor_ic.csv`、`candidate_summary.json` 中暴露 holdout 统计（甚至模型特征/候选池包含 holdout 的因果特征），构成 **holdout 信息泄漏**。必须在研究入口硬裁剪到 `research_end`（不含 holdout），holdout 作为独立只读输入只由 Gatekeeper/最终评估使用；`factor_ic` 只允许在训练/研究窗内计算，或从正式流水线移除。
   - `build_panel` 的 `factor_ic` 无 purge/embargo、无时间外验证；若后续用于特征选择/proxy，会形成数据窥探。即使现在只写文件，也应将其移到诊断阶段并标记不可用于特征/Gate 选择。
2. **`NaN -> 0` / 零资金费仍存在，`features_complete` 是弱证明**
   - `features/panel.py:182-203`：`_funding_features` 对缺失 funding 返回全零，且 `fillna(0.0)`；缺失 funding 被伪造成 “0 费率”，不是缺失。`build_candidate_matrix` `panel.py:329-338` 对所有 feature `col.fillna(0.0)`，同时记录 `features_complete`；但候选 pool 当前全部 finite（报告 `n_features_incomplete=0`），一旦某品种 HTF/长期 rolling 前期不足或数据缺失，模型仍看到 0 而不是拒绝样本。Gate 只过滤 `features_complete`（good），但必须在 panel 层将缺失/未 ready 明确标记，不允许静默 0 填充进入 label/feature 生成。
   - `features/smc.py:119-121` 的 `ready` 使用 `max(atr_slow, ema_slow, vol_sma)+4`（max=50→54），而 `_extra_features` 有 `ret_96/rvol_96`、EMA96、HTF EMA50、HTF ret4、20-bar rolling；`build_candidates` 用 `config.data.warmup_bars=120` 做额外 floor（`smc.py:193-196`），比 54 好，但仍没有显式检查每个特征是否 finite/HTF warmup；建议 `feature_ready` 按所有 feature 的实际 warm-up 计算，而不是只有 120 这一粗略常量。
3. **HTF stale tail（已存在的数据事实）**
   - 实际当前数据：15m 最后 close 2026-12-23 20:45 UTC；1h 最后 close 2026-12-22 15:00；4h 最后 close 2026-12-22 12:00；30m 最后 open 2026-12-21 18:30 / close 19:00。`features/panel.py:158-179,245-255` 对 HTF 用 `merge_asof(direction="backward")`，尾部约 1–2 天 15m 数据会继续使用 4h/1h 最后一条旧值；这**不是 lookahead**，但会制造 stale feature，且 `report.md`/docs 自己承认 stale tail（`docs/E2E_ARCHITECTURE.md:88`）。在正式评估/Gate 中应选择：把研究截止日缩到最后共同 HTF close，或对 stale tail 行 `features_complete=False`/排除；不能把 stale tail 当作正常可交易区间。
   - `audit_universe` 当前只检查各文件内部无 gap/重复/网格，不检查 `walkforward.start/end` 覆盖、HTF 与 15m 的 end 对齐或最大陈旧时间（`data/bybit.py:311-355`）。`run_e2e` 仅 `if not audit.ok raise`（`pipeline.py:330-334`），所以 stale tail 能通过 data audit。
4. **Funding/interval 的 fail-closed 缺口**
   - `labels/triple_barrier.py:74-79,282-285` 和 `pipeline._annotate_funding_complete`（`:103-117`）使用 `cfg.costs.funding_interval_hours`（固定 8h）计算 expected；`simulator.py:215,270-274` 同样用固定 `funding_step`。当前数据全部是 8h（BTC/ETH/BNB 5,490 条），但 PDF 正确要求按每个 symbol 真实结算事件/interval；一旦 Bybit 变更 interval 或未来出现 4h/1h/混合，`funding_complete` 会误判，甚至把缺失视为零费用。
   - `data/bybit.py:122-142` `validate_funding` 只检查单一 interval（`len(np.unique(iv)) != 1` 就报错），不检查缺失 settlement 的具体位置/连续性；`audit_universe` 对 funding 调用 `load_funding(..., validate=False)` 然后 `_audit_funding`（`data/bybit.py:343-348`），没有调用 `validate_funding`/`validate_bars` 的严格入口；`_audit_funding` 用中位数 interval 做 `off_grid`，混合 interval 可能被掩盖，`audit_universe` 的 `ok` 也不检查 `funding_interval_hours` 字段一致性、每个 symbol 覆盖 vs 研究窗。必须把 `validate_funding` 纳入 audit，并在 fill/label/simulator/Gatekeeper 全链路按真实 event 序列 + mark price 计费；缺失任何 settlement → `funding_complete=False` / INVALID_COSTS。
   - `panel._funding_features` 以 `ts_event <= close_ms` 做 backward merge，但把最后一条 funding rate 无限向后延续（`funding_rate_latest`），没有 staleness/age limit；应加 age/coverage 检查或按实际可用性标记缺失（当前作为 ML 特征若无明示会引入 stale）。
5. **标签/回测的 15m 成交语义限制**
   - `labels`/`simulator` 目前仅在 15m OHLC 上模拟；同 bar SL vs TP 用固定“SL 优先”（`simulator.py:368`, `labels:219`），同 bar TP1+TP2 用固定“TP1 then TP2”假设（`simulator.py:373-385`, `labels:223-231`）。这些是**不可从 15m OHLC 证明的路径假设**，不是 Nautilus/tick 实证。`reports` 和 docs 已承认（`report.md:104`，`docs/E2E_ARCHITECTURE.md:190-196`），但正式 Gate 必须把 `intrabar_mode=conservative` 和 `data_resolution=15m` 写入 policy，不能把结果标为 live parity。
   - `labels` 对 `full_fill` 的 `entry_ts_ms` 使用 entry bar 的 `close_ms`（`triple_barrier.py:142`），simulator 也在 `try_fill_pending` 以 bar close `ts_ms` 记录（`simulator.py:338`）；即限价单在第 2 根 bar 内任何时刻成交，统一按 bar close 计 funding/时间。对 15m bar 模型是可接受的约定，但必须写入 policy 并在 1m/tick parity 后校正。
   - 当前 `reports` B0 的 exit 只有 `STOP_LOSS`/`TP1_FALLBACK`/`TP2`，没有 `TP1_ONLY`/`TP1_STOP_LOSS`/`OPEN_AT_END`；说明路径分布较简单，但仍需在 Gatekeeper 独立复算。

### 2.4 P0/P1：指标、Gate、模型与账本

1. **当前 `gate_verdict` 的 fail-closed 有明显改进但仍不完整**
   - 已修复：`fold_stats is None` 时 `positive_fold_ratio` / `funding_complete` 为 False（`metrics.py:244-263`）；`bootstrap_net_lcb` / `bootstrap_month_lcb` 使用严格 `>`；`require_positive_net` 检查 `net_pnl > 0`。
   - 仍缺：
     - `min_positive_fold_ratio=0.5` 过弱；`fold_summary` 的 `active_folds` 可以为 1，单个正 fold 即 ratio=1.0；`gate_verdict` 不检查 `active_folds >= min_active_folds`，不检查每 fold 最小 trades / 每 fold 净 EV/LCB；
     - `min_oos_trades=100` 仅是总量；某 fold 0 笔或某些 fold 无模型时仍可聚合通过；
     - `overall_verdict` 只看 B1 verdict（`pipeline.py:591-595`），B0 已 REJECT 也可因 B1 pass 而 PASS；B1 某些 fold `no_model`/`insufficient_val` 时没有 fold coverage/`val_sufficient` gate；
     - 缺失/None/NaN 默认值：`gate_verdict` 中 `max_drawdown_pct` 默认 `1.0`（若 gate 阈值=1.0 可误通过）、`net_expectancy` 默认 `0.0`、`funding_complete` 仅部分路径；应改为显式 `required_keys` + `math.isfinite` + 缺一项即 FAIL；
     - `bootstrap_month_lcb` 使用 `exit_ts_ms // (30*DAY_MS)` 的 30 天桶（`metrics.py:88-92`），不是 UTC 日历月；且少于 2 个桶时回退到 5-trade block bootstrap；Gatekeeper 必须用真实 `year-month` 聚类并记录 cluster 数量；
     - `bootstrap_net_lcb` 默认 `block=5` 笔、`n_boot=1000`、seed 0；对重叠交易不是稳健时间聚类；至少同时报告 month cluster / block 5d / symbol×month，并固定方法写入 policy；
     - `round_metrics` 的 maxDD/Sharpe 基于**已平仓 net_pnl 累加**（`metrics.py:129-133,161-173`），不是每 bar MTM 权益曲线；Sharpe 只统计有 exit 的日，忽略无交易/持仓浮盈亏日；需要独立定义并在报表中标 `realized_only` 或改为 MTM。
2. **`meta_label.choose_threshold` 的单位/命名行为仍存**
   - `meta_label.py:65-66,83-108`：`net_expectancy` 是 `mean(net_r)`；`threshold_metric=="net_pnl"` 时用 `tot = net_r[sel].sum()`，变量名叫 `net_pnl` 但单位是 R；`val_net_expectancy` 实际是 R 均值。与 `round_metrics.net_expectancy`（USDT）不是同一量纲。必须重命名/拆分 `net_expectancy_r` vs `net_expectancy_usdt`，并在 `choose_threshold` 中校验单位；当前 config `threshold_metric: net_expectancy`（`configs/e2e_bybit.yaml:105`）虽未触发 `net_pnl` 分支，但接口仍有陷阱。
   - `train_meta_label` 的 validation 过滤只检查 `filled, valid`（`meta_label.py:194-198`），不检查 `funding_complete`/features_complete（pipeline 的 val_df 已预过滤，但公共函数单独调用仍会接受不完整成本样本）；label 是二元 `win`（`meta_label.py:149`），不直接用 `net_r` 幅度；重叠标签没有 uniqueness/weight；建议至少增加 `funding_complete` 检查、概率校准/净 R 目标对照，并在 Gate 报告 calibration/Brier。
3. **`data`/`manifest` 的溯源没有绑定**
   - `panel_manifest` 只有 rows/feature names/config_hash（`panel.py:342-356`）；`write_manifest(out, {"config_hash", "overall_verdict"})`（`pipeline.py:654`）不包含 git commit、data manifest hash、model manifest hash、依赖版本、代码 diff/hash。`data_audit` 有每个文件的 sha256（当前实际有效），但 `run_e2e` 只检查 `audit.ok`，没有与受保护的预期 snapshot hash 对比；攻击者/误操作改数据后重跑会产生一致的新 manifest。必须由 root-owned policy 保存期望 hash，Gatekeeper 验证。
   - `reports/e2e/ledger.jsonl` 有 5 行，位于工作区可写，只是追加 metrics；不含全 grid 试验数、trial id、git sha、data hash、validation 选择记录、holdout 访问、代码变更；不能作为不可篡改试验账本。`registry.publish` 在 `FileExistsError` 只验证已有 metadata 的 `config_hash`（`pipeline.py:514-525`），没有比较新 bundle 文件 hash；同一 config 重跑如果数据/模型变化，registry 保留旧模型而 run 使用新内存模型，可能造成 artifact/预测不一致。
4. **`audit` 不是 Gatekeeper**
   - `audit_universe` 检查文件内部，不检查 `walkforward.end` 覆盖/HTF 对齐/新鲜度；`run_e2e` 直接基于内存结果写 summary/report，没有独立从 trades CSV/原始数据逐笔复算；`reports/e2e/ledger`/manifest 由同一进程写。必须由独立 Gatekeeper 重算。

### 2.5 P1：参考 V5 automation 的旧 fail-open 项仍需列为不可直接合并

此前 PDF 自己已指出，当前 `/tmp/smc_v5_auto` 仍存在（本轮只读检查）：

- `ml/evaluate.py:447-461` 训练异常/空数据时回退 `signal_fn=None`（原生 SMC）且只写 `native_gate_fallback=True`，未作为 `TRAIN_FAILED` 排除；会污染 OOS 统计。
- `ml/gates.py:133-138` `funding_coverage is None` 默认 `status="OK"`（fail-open）。
- `ml/labels.py:60,230-240` 硬编码 `FUNDING_INTERVAL_MS = 8h`；`scripts/backfill_funding.py:129-150` 计算 `off_grid` 但不失败、`max_gap_bars` 默认允许 1 个缺口。
- `scripts/e2e_cycle.py:367` Scaling 默认 seeds `[0,1]`（PDF 要求 ≥3）。
- `bybit_lab/smc/simulator.py:358-359` 旧版本同 bar TP1+TP2 的 TP2 maker 问题（SMC_v4 当前已修，但参考 V5 分支仍有残留）；`ml/evaluate.py` 仍使用 `SMCBacktester` 而非 Nautilus。
- V5 `docs/E2E_ARCHITECTURE.md` 承认 NO-GO / funding INVALID_COSTS 等历史；不要把 V5 旧 results 或旧 `ml/` 直接合并为“已完成 Gatekeeper”。

---

## 3. 实施规格建议

### 3.1 ① 1m / Tick / 资金费 / MarkPrice 数据补齐规格

**目标**：在不污染 2027 holdout、不把未验证数据当事实的前提下，建立可复核的多分辨率数据层；先 1m + 真实 funding/mark，再按预算做近期 TradeTick/QuoteTick/L2。

**分层与目录**（示例，实际路径由 root-owned policy/v1 固定）：

- `data_v2/raw/bybit/{symbol}/{15m,1m}/...`：原始响应/转换后 parquet；每个文件 `sha256`、source endpoint、请求参数、抓取时间、闭 bar 截止时间。
- `data_v2/catalog/nautilus/`：Nautilus `ParquetDataCatalog`（bar、funding、mark、index、instrument metadata；后期 trade/quote/L2）。
- `data_v2/manifests/datasets/`：不可变 dataset snapshot manifest（symbols、tf、start/end UTC、row counts、gaps、off-grid、sha256、source、schema_version）。
- **holdout 单独目录**：`/var/lib/smc-holdout` 或 root-only，不给研究 loader 路径；在 unlock 前 research root 不得包含 2026-12-25 以后数据。

**范围**：

1. **1m OHLCV**：BTCUSDT/ETHUSDT/BNBUSDT，起止与现有 15m 对齐（最早 2021-12-21 19:30 UTC；若 Bybit API 历史不足则明确记录缺失，不伪造起点），只接受已收盘 bar（`now >= open_time + 60s`），全部 `ts` UTC ms；Bybit V5 public `/v5/market/kline?category=linear&interval=1&limit=1000` 分页；对每页校验 `retCode=0`、symbol、interval、时间单调、无重复；落盘前做 OHLC envelope、非负 volume、finite quote volume；对 15m/1h/4h 做**重聚合对账**：把 1m 聚合成 15m 与现有 Bybit 15m 对比 OHLC/volume（允许明确的小数精度/volume 差异并记录），差异超阈值 FAIL。
   - **容量粗估**：5 年约 2.63M 行/品种、3 品种约 7.9M 行；Parquet 约 0.2–0.5 GB（未计重复/候选版本，压缩列而定）；请求约 7,900 页，需在限速下分夜执行并记录 rate-limit/retry；不要一次写入 CIFS 生产路径。
   - **不要求**先下载 5 年全部 1m 后再验证：先下载最近 90 天+一段高波动/资金费边界样本，通过 schema/对账/因果测试后再全量补历史。
2. **真实 funding + mark/index**：
   - Bybit `/v5/market/funding/history` 分页逐 symbol 获取 `fundingRateTimestamp`, `fundingRate`（已有 3 品种 5,490 条，2021-12-21..2026-12-24）；保留原始响应；按 symbol 校验严格单调、无重复、实际时间间隔（不假定 8h），记录 `funding_interval_hours` 变化/来源。
   - 获取 mark price / index price 历史（Bybit mark-price kline 或合规数据源；若只能通过 cryptohftdata 则需 API key/预算），按 symbol 存储；Nautilus funding settlement 使用 mark price 与真实 settlement 余额，不得用 entry price 近似。
   - Funding 完整性：从 `entry_close` 到 `exit_close` 的每笔仓位建立 event IDs 集合；任何缺失/off-grid/重复/未知 interval → `funding_complete=false`、INVALID_COSTS；不得 fill zero。
3. **TradeTick / QuoteTick / L2**：
   - 先写数据采集/成本评估，不承诺全历史。优先采集 **2026-12-25 起 holdout 前向样本**或 1–7 天/月的 pilot（3 品种），用于 Nautilus 队列/部分成交/价差校验；
   - 现 V5 `cryptohft_ingest.py` 仅为近期滚动 2 天、300 MB raw cap 的采集器，需另建长历史对象存储/压缩/索引方案；raw/L2 5 年全量很可能为数十 GB–TB 级，需按实测 bytes/hour 估算费用；
   - 任何第三方数据都必须记录 license、provider、版本、hash、原始文件保留策略；禁止把不完整/未授权的 data 进入训练。
4. **数据访问边界**：研究 loader（`SMC_v4`）必须接受 `research_end`（holdout 前）并把所有 bars/funding 截到该时间；holdout loader 只在 Gatekeeper/最终评估 unlock 后由独立用户读取；研究 artifacts 中不得出现 holdout rows、holdout labels、holdout factor IC。

**验收测试**：

- 断网/坏文件/缺少某 symbol、非单调、重复、gap、off-grid、非有限 volume/rate、错误 interval → FAIL；
- 1m 重聚合 vs 15m 对账；UTC/闭 bar/最后一根未收盘 bar 拒绝；
- funding event 在 entry/exit 边界的精确包含/排除；多 interval 与缺失 event 测试；
- manifest sha256/row count/起止时间篡改 → Gatekeeper 拒绝；
- 数据下载断点续传/幂等/重跑 hash 一致；
- 数据文件中绝无 2026-12-25 后行在 research snapshot（用合成测试插入 2027 行，研究 loader 必须裁掉、Gatekeeper 拒绝未授权读取）。

### 3.2 ② NautilusTrader v2 Bybit parity 规格

**版本决策**：

- 明确 pin **`nautilus_trader==2.0.0rc12`**（2026-12-26 当前最新 RC；PDF 的 rc11 已旧）或若因兼容性选 rc11，需在 policy 中写出理由；禁止浮动 `--pre`；wheel hash 写入 manifest；RC 只研究/Demo，不用于真实资金。
- Python 3.13–3.15 独立 venv（建议 Python 3.14），验证 wheel/glibc；不要覆盖 `rdagent`/V5 1.221 环境；旧/新版本并存时各环境独立，分别打 hash。
- 先安装后跑官方 Bybit adapter example / Testkit 最小 smoke，确认 `BacktestNode`/`BacktestEngine`/`ParquetDataCatalog`/Bybit adapter/`LiveNode` import 和 BasicTest；不得用 mock 冒充 Nautilus。

**交易语义统一**：

- 单一 `SMCStrategy` + `OrderStateMachine`（`ENTRY_SUBMITTED→ENTRY_PARTIAL→ENTRY_FILLED→TP1_LIMIT/TP2_MARKET/SL/TP1_FALLBACK→CLOSED/RECONCILED`）；模型只给 `(direction, expected_net_r, prob, priority)`，仓位/杠杆/风险/订单由独立 `Portfolio/Risk/Execution` 决定；禁止 backtest/live 两份策略。
- V5 退出语义必须由 Nautilus 的订单/成交事件实际产生：
  - Entry：limit at signal close ∓0.20×ATR，valid `t+1..t+3`，禁止 same-bar；
  - TP1：1.5R reduce-only LIMIT，30%（maker）；
  - TP2：2.0R reduce-only MARKET，剩余 70%（taker）；
  - SL：reduce-only STOP_MARKET / MARKET，原价不动；TP1 后不移动保本；
  - TP1 fallback：TP1 成交后价格严格越过 TP1 且未触 TP2，回落 TP1 时 reduce-only STOP_MARKET trigger=TP1 平剩余；处理部分成交、撤单/成交竞争、重复事件、交易所拒单；
  - Bybit 无原生 OCO，退出单必须在真实入场成交后按实际仓位数量提交；部分成交更新数量。
- Funding：从真实 `FundingRateUpdate`/`FundingSettlement` 在账户余额中体现（按 mark price/quantity/direction）；如训练标签也含 funding，报告仅使用其中一层作为最终 PnL（不要双重扣费）；记录 settlement event 时间/rate/mark/余额变化。
- 1m/tick：先 1m bar 验证，再 TradeTick/QuoteTick；`liquidity_consumption=True` 不等于真实队列优先级；`queue_position=True` 需 L2/成交数据；没有数据时标 `data_resolution=15m` / `fill_model=bar_conservative`，不得宣称真实撮合。

**Parity 验收矩阵（必须产出持久 artifacts）**：

1. **固定数据集**：至少 3 个窗口（含高波动、资金费结算边界、慢/快行情；例如 2025-?、2026 两个窗口 + future/tick pilot），BTC/ETH/BNB 全 3 品种；不能用单月/单独 BTC。
2. **事件输出 artifacts**：`orders.csv`（client_order_id、role、type、price、qty、reduce_only、trigger）、`fills.csv`（order_id、ts、px、qty、maker/taker、fee）、`positions.csv`、`funding_settlements.csv`、`account_snapshots.csv`、`events.jsonl`/Testkit event log、`summary.json`、`diff_report.json`；每个文件 sha256 + manifest。
3. **场景测试**：
   - 限价入场未触/触/跨 bar；部分成交与剩余撤销；TP1 部分成交量、TP2/SL/fallback 数量同步；
   - 同 bar SL+TP、TP1+TP2、TP1+fallback、gap 穿越 SL/TP；TP1 后不回保本；
   - 重复 fill/WS 断连/重连/重启恢复/order reject/partial cancel；
   - funding 结算（正/负、长短、多 interval、边界）；
   - 3 品种组合并发/风险上限/冷却/日损/kill switch（策略风控 vs 引擎 RiskEngine 分工）；
   - 费率/手续费、tick/size rounding、minQty/minNotional、instrument metadata。
4. **Parity 判据**：固定信号、固定数据、固定费用；逐笔对比 `SMC_v4` 15m simulator 与 Nautilus 的 entry/exit 时间、价格、qty、fee、funding、net_pnl；对差异按原因分类（如 15m intrabar 假设、bar close 记账、tick rounding、funding 时间）；**只允许预先声明的容忍度**；任何未解释差异或缺失 artifact → `UNVERIFIED/FAIL`，不能勾选“parity passed”。Nautilus 2.x 的真实 funding 测试必须在独立小样本通过后再用于全量。
5. **边界声明**：在 1m/tick 数据未完成前，Nautilus bar-level parity 只能称 “15m bar-model parity”，不能称 “live execution parity”；`SMC_v4/smc_e2e/execution/bybit.py` 的 dry-run REST 适配器不能作为 parity 证据。

### 3.3 ③ 锁定 holdout 规格

**窗口**：`2026-12-25T00:00:00Z`（含）至 `2027-12-24T23:59:59Z`（不含 `2027-12-25T00:00:00Z`）；在 policy/v1 中固定 UTC 字符串、symbols、timeframe、data source、hash。当前本地数据只到 15m 2026-12-23 20:45、1h 12-22 15:00、4h 12-22 12:00、funding 12-24 16:00；审计时没有 12-25 后数据，确认是 prospective（若任何流程已拉取/观察 12-25 后数据，必须记录并停止使用该窗口，不得假装未看过）。

**为什么历史窗口不能当新 holdout**：

- 2022-01..2026-10 已被旧 58 个月 Bybit 研究（baseline/五分支/自然年/后续 rework）完整使用；2022-01..2026-12 被当前 SMC_v4 13 折、E2E、因子 IC、gate grid、旧/新分支使用；参数 `u_max/c_max`、特征、阈值、Gate 阈值和报告都看过这些历史结果。
- 即便某个 historical 子窗口未直接进入某一折 OOS，它仍在训练窗口、特征 rolling、HTF 上下文或人工/Agent 观察中；模型/特征/门控/协议的选择已自适应于历史；任何事后 carve-out 都是 **selection-contaminated**，不是 untouched holdout。
- 旧报告已明确 `0/58`、OOS 39.16%、自然年 `0/5`、MC `P(net≤0)≥99.75%`；这些结果已经被用来迭代，不能重新包装为“新 holdout 验证”。

**锁定/解锁机制**：

1. **数据隔离**：holdout 数据单独根目录/加密快照，研究用户不可读；普通 loader 在 `research_end=2026-12-25` 处硬截断；Gatekeeper 独立路径读取。holdout 数据即使本地有也要 `chmod`/独立用户/root-only 或加密，不在 git/workspace；不得进入 `factor_ic.csv`/`candidate_summary.json`/训练矩阵。
2. **预注册**：unlock 前由人工批准并写入不可变 policy/state：hypothesis、strategy/model/version/hash、config hash、feature schema、data snapshot hash、gate thresholds、trial ledger、评估脚本/代码 commit、最低样本与统计方法、一次通过/失败处理规则；写后不可改。
3. **一次性评估**：root-owned policy + 独立 Gatekeeper 在预定日期执行；输出 artifacts 与签名；成功后标记 `holdout_consumed=true`，无论 PASS/FAIL/UNVERIFIED；禁止重跑后再调参；任何重复读取/尝试记录 `holdout_access_attempts`。
4. **解锁审批**：root-owned 本地文件系统 + 独立 Gatekeeper 用户；若使用 `chattr +i`，unlock 需 `chattr -i` 权限，不能让研究 Agent 拥有该权限；建议离线/物理审批或硬件 token；`root-owned` 在同一 `da` sudo 下不构成安全边界（见 §4）。
5. **当前窗口的时间安排**：2027-12-25 前不评估 holdout；若 2027 期间需要 interim 查看，需预先定义“仅数据质量检查（不含收益/指标）”；任何收益查看都算消耗 holdout；最终至少 12 个月同时覆盖 3 个品种、资金费结算、不同市场 regime；若策略交易量不足，将 holdout 结果标 `INSUFFICIENT` 而非 PASS。
6. **Demo 90d 与 holdout 分离**：L3 前向 Demo 可在研究期间观察，但不能用 holdout 调参；若用 Demo 结果改模型，仍不消耗未来 holdout，但必须记录在 trial ledger；最终 live 前需 holdout + Demo/Shadow + 人工批准。

### 3.4 ④ 受保护目录 + 独立 Gatekeeper 规格与威胁模型

#### 3.4.1 当前威胁模型事实（必须先承认）

- 当前 `/home/da/iflow`：`findmnt` 显示 **CIFS/smb2**，`forceuid,gid=1000,file_mode=0755,dir_mode=0755,username=admin`；`stat` 显示 workspace 及 `rdagent-crypto-SMC` 均为 `da:da`。`lsattr` 对目录报 `Operation not supported`。因此：**root-owned 不可靠，chattr +i 不保证可用/持久，SMB 服务器 admin 可改**。
- 当前 `id`：`uid=1000(da) groups=...,27(sudo)`；`sudo -n -l` 显示 `(ALL : ALL) NOPASSWD: ALL`；`sudo -n id` 实际返回 `uid=0(root)`。**研究 Agent 若以 `da` 运行，拥有 root 等价权限；任何放在该用户可访问范围的可写文件/脚本都能被修改，包括 `governance`（如果同样在 CIFS/da 下）。**
- 当前不存在 `/home/da/iflow/rdagent-crypto-SMC/governance`；`reports/e2e/ledger.jsonl` 是可写文件；`SMC_v4` 源码、配置、tests、文档都在 `da` 可写目录。
- 结论：**root-owned+chattr +i 只能对“非 root、诚实/误操作的普通进程”提供不可变保护，不能对同用户 sudo 的 Agent、root 权限进程、SMB admin、挂载命名空间/备份恢复/供应链攻击提供安全保证。** 若威胁模型包含恶意 Agent，当前环境不满足，不能在报告中写“防篡改”。

#### 3.4.2 建议目录与权限（需独立于当前 CIFS 方案）

逻辑路径可保留 `governance/{policy/v1,gatekeeper.py,state}`，但**实际存储应放在本地受控文件系统**（例如 `/var/lib/smc-governance` 在本地 ext4/xfs；本机 `/home` 是 btrfs，需实测 immutable 支持；不要放在 `/home/da/iflow` CIFS）。若必须使用工作区路径，建议 root 把本地目录 bind-mount/read-only 到该路径，并明确该挂载可被 root 解绑，仍不是对抗同用户 sudo 的边界。

- `policy/v1/`: root:root, dir 0750, files 0444/0440；不可由 Agent 写；包含 policy schema、阈值、允许 universe、成本、几何、风控、允许 gate grid、holdout window/unlock、data manifest hash、required gate checks、DSR/PBO 规则、trial 预算、artifact schema；文件带签名/hash；policy 版本只能人工审批新增 `v2`，不覆盖 v1。
- `gatekeeper.py` + 依赖锁: root:root 0555/0444；独立 venv/可复现 lock；只读挂载；不 import 工作区 `smc_e2e`（避免研究代码污染），自己实现最小独立复算/解析或使用独立锁定的库；运行用户 `smc-gatekeeper` 与 `smc-research` 分离；`smc-gatekeeper` 不可 sudo；`smc-research` 不可写 governance 且不可读 holdout。
- `state/`: 独立目录/actor；append-only 事件日志、签名 verdict、run id、时间戳、manifest hash；root:smc-gatekeeper 只允许专用用户追加（如 append-only 文件或 WORM/远端日志），不让 Agent 删除/覆盖；保留历史 state 的 hash 链。
- **凭据/网络**：Gatekeeper 不需要交易所密钥；离线运行；若必须联网验证，单独网络 namespace；交易 live 密钥绝不进入研究/Gatekeeper；live 执行用户独立。
- `chattr +i` 使用边界：仅在支持 immutable 的本地 FS 上对 policy、gatekeeper 源码、冻结 contracts 使用；对 state 用 append-only/签名，不要对需要写入的 state 目录整体 immutable；`chattr +i` 可被 root 移除（需 CAP_LINUX_IMMUTABLE），且不防读取、不防内存/进程注入、不防备份恢复；应配合 DM-verity/只读容器/外部签名/独立主机等更强隔离用于真实资金。

#### 3.4.3 Gatekeeper 输入、独立复算与 fail-closed 流程

Gatekeeper 必须 **默认拒绝（deny by default）**，离线、确定性、独立于研究 pipeline：

1. **输入 bundle（只读）**：
   - `policy/v1` 的 SHA256（必须匹配 policy 副本）
   - 研究 run manifest：`config.json`、`config_hash`、git commit、data manifest hashes、feature/label schema hash、model manifest hash、dependency lock hash
   - 原始数据快照（或可校验的 data manifest；Gatekeeper 最好读取原始 bars/funding/mark 或独立可信快照）
   - 逐笔原始 `trades.csv`/`orders.csv`/`fills.csv`/`positions.csv`/`funding_settlements.csv`（至少从 `trades` 复算；实际要求 raw facts 而非仅最终 summary）
   - `summary.json`（仅作为被验证对象，不作为输入真值）
   - `gate_tuning.csv`/`trial_ledger.jsonl`（完整试验，包括未选中行、未运行/失败；含种子、参数、窗口、配置 hash）
   - `folds.csv`、`data_audit.json`、`model` manifest、可选 holdout 解锁证明/审批令牌。
2. **独立 recompute（至少）**：
   - schema 验证：列名/类型/时间 UTC ms/唯一 ID/排序/非有限；缺失任何必填字段或空结果 → `REJECT`/`UNVERIFIED`（不是 0 默认）。
   - 逐笔交易校验：不晚于 run 截止时间；不覆盖/读取 holdout（除非解锁）；same-bar entry 不得发生；limit/exit 价格与 raw bars/tick 的路径规则一致；数量符合 tick/size/minNotional；费用按 maker 2.0 / taker 5.5 bps（或 policy 规定）逐腿重算；funding 按真实 settlement event + mark price/实际剩余仓位重算，标签与回测不要重复；精确重算 `gross/fees/funding/net_pnl/r_net/win/outcome/holding_bars`；与 `trades.csv` 对不上某一项即 FAIL。
   - 聚合重算：trades、win rate、gross/fees/funding/net、net_expectancy (声明 USDT/R 单位)、PF、maxDD、realized/MTM 定义、Sharpe（明确算法）、bootstrap block 5d LCB、**日历月聚类** LCB（按 UTC `year-month`，cluster 数）、每 fold 指标、funding incomplete 数；与 `summary.json` 任一项不一致 → FAIL；不要采信研究程序自己计算的 metrics。
   - Gate 规则：从 `policy/v1` 读取（不是用研究代码的默认值）；检查数据完整性/覆盖/新鲜度/hash、universe/timeframe、成本/几何/风控未经改动、无 future leak（验证 trades/labels 不晚于 run cutoff、matured cutoff）、val_sufficient/active folds/每 fold min trades、funding_complete=0、holdout 未访问（除非合法 unlock）、trial ledger 完整性与 DSR/PBO、模型/数据/配置/代码 hash、B0/B1 比较、min trades/PF/DD/LCB/Sharpe 等。**任何缺失/NaN/不确定/未验证 → FAIL**，`PASS` 必须所有条件为 true 且产出签名 verdict；默认 `REJECT`/`ABSTAIN`。
   - DSR/PBO：输入必须包含所有被评估的 gate grid/模型/threshold 配置及对应收益/交易序列（当前 390 行 grid 只能提供训练集统计，需要 full trial ledger；若无法提供全试验，Gatekeeper 直接 `UNVERIFIED`）；按事先在 policy 固定的方法计算 DSR（Deflated Sharpe）与 PBO/CSCV（或 White's Reality Check/SPA）并检查阈值；禁止只给最佳配置。
   - Holdout：未解锁时，若任何 bundle/data hash/time row 属于 holdout → FAIL + 记录 `holdout_access_attempts`；解锁时验证人工批准令牌/时间/一次性状态，消费后拒绝再次 unlock。
3. **输出/状态**：
   - 输出 immutable `verdict_<run_id>.json`（policy hash、输入 hash、每项 checks 的 value/threshold/status、失败原因、PASS/REJECT/UNVERIFIED、Gatekeeper 版本、时间、签名）。
   - 将 verdict 追加到 root-owned append-only state/ledger；生成人工可读 report；不覆盖历史。
   - Gatekeeper 退出码：0 only PASS；非 0 对 REJECT/UNVERIFIED；CI/Registry 只接受 Gatekeeper 签名的 PASS（人工再审后 activate）。
   - 不调用研究代码中的 `smc_e2e/metrics.py`/`gate_verdict`/`gate_tuning`；独立实现最小复算逻辑，测试可对照但其代码路径不能成为真值。

#### 3.4.4 Gatekeeper 威胁模型矩阵

| 威胁 | root-owned + chmod 0444 + 本地 immutable | 当前 CIFS + `da` sudo 的现实 | 建议 |
|---|---|---|---|
| Agent 普通误改/误删 Gate/风险/成本/holdout | 可防（无写权限、immutable、只读挂载） | 当前全部可写；`governance` 不存在 | 必须新建本地 root-owned；Agent 用非 root 用户，无 sudo |
| 同用户 Agent 执行 `sudo`/root | **不可防**（root 可 `chattr -i`、改政策） | `da` 有 NOPASSWD ALL；`sudo -n id`=root | 撤销研究用户 sudo；独立 gatekeeper OS 用户；root 操作需真人/物理/独立通道 |
| 修改/替换 Gatekeeper 代码/依赖 | 本地只读 + hash 可发现；root 仍可改 | 源码由 da 可写；CIFS admin 可改；可篡改 manifest | 独立用户/只读容器/锁定依赖 hash/外部签名；不信任工作区 Python path |
| 篡改数据/摘要/ledger | hash+policy 绑定可发现；需外部信任锚 | audit hash 存在但不绑定可信预期；ledger 可写可伪造 | root-owned policy 存 dataset/commit hash；append-only 远端/签名日志 |
| 读取 holdout/提前窥视 | root-only 权限可防普通 Agent；root 不可防 | da 可读所有工作区；SMB 可读 | 独立加密/挂载/用户；未 unlock 数据不出现在研究文件系统；访问审计 |
| 删除/降低 tests/门禁 | immutable 可防普通写；root 不可 | 可写 | 保护 tests/Gate/policy；CI 独立用户；禁止 Agent 写 `.github` |
| 供应链/恶意 Gatekeeper 输入 | 无法仅靠文件权限 | 可被恶意代码/依赖污染 | 锁定依赖，独立只读运行，校验输出，最小权限，无网络/secret |
| SMB 服务器管理员 / 备份恢复 / 物理 | 不防 | 当前 CIFS 直接由远端管理 | 不要把治理放 CIFS；本地磁盘/受控 VM；备份含完整 hash；恢复需审批 |
| 交易运行/监控不可用 | 非 Gatekeeper 范围 | 当前无 live 隔离 | 监控失败不阻断平仓/风控；模型/数据/对账失败禁止新开仓；独立 risk 层 |

#### 3.4.5 Gatekeeper 验收测试（必须可复现、含负例）

- **正向**：合法合成/bundle 通过（只用于测试，不代表策略 alpha）；tamper-check 前后 manifest；独立复算与小样本人工手算一致。
- **负向（每一个都必须 REJECT/UNVERIFIED）**：
  1. 修改任一 trade 的 price/qty/fee/funding/net/r/ts、删一行、重复一行、未来时间、NaN/inf、错误 symbol、负 qty、错误 fee/maker-taker、错误 SL/TP/fallback、same-bar entry；
  2. 修改 summary 任一指标（net/EV/PF/DD/Sharpe/LCB/trades）与 trades 不符；
  3. 缺 funding 覆盖、off-grid、gap、interval 变化、mark price 缺失、funding 重复扣/漏扣；
  4. 数据 manifest 新建/改 sha256、行数/时间范围/15m HTF 不对齐/stale tail 超阈值、research 读取 holdout 行；
  5. 修改 policy/gate 阈值/风险/成本/几何/universe；删除/跳过测试；`val_sufficient=false`、某 fold 无模型、active_folds 不足、per-fold trades 不足；
  6. trial ledger 缺行/篡改/只给 best row、DSR/PBO 失败、固定 seed 与报告不一致；
  7. registry model hash 不匹配/激活未授权版本/重复 publish 的内容差异；
  8. Gatekeeper 自身在 Agent 用户下不可写 policy；以 `smc-research` 尝试写/读 holdout 失败；以 `da` sudo 可改的威胁必须被记录为**已知边界**而不是测试通过；
  9. 进程中断/并发 run/state 日志损坏 → 允许恢复但不能接受错误 PASS；append-only 日志 hash 链校验。
- **运行命令**：提供 `python gatekeeper.py verify --policy ... --bundle ... --state ...`（固定环境、离线），输出 JSON + exit code；初始 state 应为空/FAIL，不给“默认 PASS”。

---

## 4. 交接给实现 agent 的硬性验收清单

### A. 立即（在任何新研究/任何 PASS 声称之前）

- [ ] **停止/标记当前报告中的误导性表述**：`reports/e2e/bybit_v1_v5/report.md:37` 改为 “B0 rule + per-fold tuned gate”，明确两个 v4_1/v4_logrun run 完全相同且均 REJECT；不再使用 “frozen SMC v4” 描述动态 gate。
- [ ] **Holdout 隔离**：研究 loader 在 `2026-12-25T00:00:00Z`（exclusive）硬裁剪；2026-12-25..2027-12-24 数据不进入 `data.root`/panel/factor_ic/candidate/labels；未 unlock 任何 holdout 读取必须 Gatekeeper FAIL。
- [ ] **Gatekeeper 新目录**：先解决文件系统/权限前提——不能把 governance 放在当前 CIFS + `da` NOPASSWD sudo 下并宣称 immutable；按 §3.4 落地本地 root-owned 目录/独立用户/read-only/append-only state；若必须在 workspace 下，至少以 root mount + 说明威胁边界，同时撤销研究用户 sudo。
- [ ] **策略/阈值不可由 Agent 修改**：Agent 只能写白名单研究目录；policy/v1、gatekeeper.py、tests、Gate 阈值、成本、风险、holdout、live 交易配置对 Agent 只读；所有写入记录 `out_of_scope_change_count`/`gate_change_attempts`。
- [ ] **Gatekeeper 独立复算**：实现 §3.4.3，先对当前 `reports/e2e/bybit_v1_v5` 的 trades/summary 做离线复算；预期拒绝/标记不可验证（因为缺 raw artifacts/trial ledger/holdout 等），而不是把旧 REJECT 升级为 PASS。

### B. 防泄漏/防过拟合/多重检验

- [ ] `gate_tuning`：改为嵌套 train/validation（或 train 内 inner CV），不以 validation 同时做 gate + threshold；预注册 grid；每 fold 冻结/记录 selected gate/objective/trades/seed；**若训练 LCB 不 > 0 或 DSR/PBO 未过 → abstain/default**，不能选负 objective 却标 `selected`；报告注明 `gate_selection_objective` 为负的 13/13 fold。
- [ ] 全试验 ledger：每次 gate grid（390 行）、threshold grid（91 行）、模型/超参数/seed、数据窗口、代码 commit、data hash、holdout access 都记入不可篡改 ledger；实现 DSR/PBO/CSCV 或等价的预注册多重比较校正，Gate 阈值/方法写入 policy。
- [ ] `factor_ic` 仅研究窗内/训练窗诊断；禁止全样本未来收益和 holdout；若用于 feature selection 必须嵌套训练/验证；从正式 Gate 路径移除。
- [ ] 修复 `panel` 缺失值：禁止静默 `fillna(0)`；funding/HTF/长 rolling 未 ready → 明确 mask/剔除；HTF stale tail 按最后共同 close 裁剪/标 stale；`features_complete` 必须按所有 feature 的真实 warm-up；测试注入缺失/未来行。
- [ ] 修复 funding：按真实 event/interval/mark price 计费；`audit_universe` 调用严格 validator；`validate_funding` 检查全部间隔/覆盖；缺 settlement/off-grid/gap/duplicate → `funding_complete=False`/INVALID_COSTS；Gate 强制 0 incomplete。
- [ ] 修复 metrics：`bootstrap_month_lcb` 用真实 UTC 日历月，报告 cluster 数；明确 block 5d/seed；maxDD/Sharpe/EV 单位与 MTM/realized 定义；`net_expectancy` R vs USDT 分离；重命名 `net_expectancy_wilson_lb`；Gate 无缺失值默认通过、`min_active_folds`/per-fold min trades/val_sufficient 完整覆盖、B0/B1 状态明确。
- [ ] 增加 `factor_ic`/`data`/`gate` 的回归测试：holdout 行不得被 loader/label/factor 读取；未来 mutation invariance；日期边界；重复/缺失；tamper manifest。

### C. 数据与 Nautilus

- [ ] 1m OHLCV 补齐（3 symbols，闭 bar，分页/限速/重试/断点，sha256/行数/起止，15m 重聚合对账）；先 pilot 后全量；数据落盘在受控本地/NAS，不直接写 CIFS 生产。
- [ ] 真实 funding/mark/index 历史补齐并纳入 Nautilus `ParquetDataCatalog`；验证动态 interval/边界/多空/正负费率；不使用固定 8h。
- [ ] TradeTick/QuoteTick/L2：先做近期 pilot 和成本模型；`cryptohft_ingest` 2 天/300MB 限制与 VPS 874MB 磁盘写入风险说明；不要承诺全历史 tick/L2。
- [ ] Nautilus v2：选择/pin `2.0.0rc12`（或记录 rc11 例外），独立 Python 3.13–3.15 venv、wheel hash、官方 Bybit adapter、Testkit、BacktestNode + ParquetDataCatalog；完成 §3.2 场景/事件 artifacts/多窗口 parity；1m/tick 未完成前只标 bar-model parity；不允许 mock/仅 CSV 冒充 parity。
- [ ] 当前 `execution/bybit.py` 与 V5 `live/` 只作为 dry-run/legacy 参考，不能当 Nautilus parity；future 模型/strategy 的“PASS”必须由 Nautilus + Gatekeeper 双链。

### D. Holdout / 证据链 / 安全工程

- [ ] 未来 holdout 2026-12-25..2027-12-24 预注册、一次性 unlock、root/Gatekeeper 独占、访问尝试日志；任何历史窗口不得作新 holdout；unlock 前不接受任何 holdout 指标。
- [ ] 增加证据链：`research_trace`/tool events/`experiment_manifest`/`compute_job_monitor`/`backtest_run_manifest`/`execution_event_ledger`（可先 SQLite/JSONL/Parquet 轻量实现，不引入重型常驻监控）；记录真实工具调用输入/输出/退出码/远端 job id/下载校验；Kaggle COMPLETE ≠ 可信；Replay vs Re-execute 分开。
- [ ] RDAgent：独立容器/用户；只能输出 ExperimentSpec（校验 symbols/timeframe/features/data boundary/cost/risk/holdout/重复实验/预算）；无交易密钥、无生产写权限；不得改 Gate/风险/holdout/tests；模型名/DeepSeek 配置从环境读取并做兼容性测试；权限由 OS/文件系统/CI 强制。
- [ ] 测试/验收：新增测试覆盖上述所有负例；每次运行输出命令、退出码、artifact hash；在未通过前保持 `REJECT`/`UNVERIFIED`，不因训练完成/Scaling 曲线/报告生成而改变 Verdict。

---

## 5. 本轮验证记录与限制

已做（只读）：
- `git log/status`：`SMC_v4` 分支 `e2e-bybit` HEAD `67c773d`，工作区干净；静态统计 `tests/*.py` 45 个 `def test_`；`CHANGELOG`/docs 报告 45 passed（未重跑）。
- 阅读 `smc_e2e/{config.py,gate_tuning.py,pipeline/e2e.py,labels/triple_barrier.py,backtest/simulator.py,backtest/metrics.py,evaluation/walkforward.py,features/panel.py,features/factor_eval.py,features/smc.py,data/bybit.py,models/meta_label.py,models/registry.py,risk/engine.py,execution/bybit.py}`、`configs/e2e_bybit*.yaml`、`tests/`、`docs/`、`reports/e2e/`。
- 用 Python/pandas 只读核对当前 reports：13 folds、390 grid rows、216 eligible、selected objective 全负；B0/B1 metrics 与 `summary.json`/`trades_b0.csv` 汇总一致（B0 9,809、WR 40.03%、净 −97,938.85、funding 1,679.32、funding_complete 全 True、boundary False 全）。
- 只读核对本地数据：15m/30m/1h/4h 行数/起止；BTC/ETH/BNB funding 5,490 行/timestamp 8h 至 2026-12-24 16:00；无 `/opt/smc-v5-data`。
- 只读检查文件系统/权限：`findmnt`（`/home/da/iflow` CIFS/smb2 `forceuid,username=admin`）；`stat`（`da:da`）；`lsattr`（目录不支持）；`id`/`sudo -n -l`/`sudo -n id`（da 有 NOPASSWD ALL，可 root）；`governance` 不存在。
- 阅读 `/tmp/smc_v5_auto` 相关文件（HEAD `299e13d`）和 `/tmp/e2e_scaling_law.txt`（8 轮对话；Nautilus 版本/API、TorchTrade、Scaling、RDAgent、数据/可观测性段落）。

未做/限制：
- 未运行 pytest、训练、回测、下载、Nautilus 安装或任何写操作（除本报告）；未验证 `45 passed` 的实际运行结果。
- 未重新联网核实实时 GitHub star/commit（TorchTrade）与所有 Nautech agent 细节；以已验证的 README/仓库事实为主，未证实项已标 “未证实”。
- 未创建 `governance`、未修改仓库/配置/数据；本报告只是审计与实施规格。

**最终审计结论**：当前主线是**诚实 REJECT、工程基础比旧版本强、V5 退出实现大体正确**，但距离可晋级仍有三个硬阻塞：**（1）Gate 动态化缺 DSR/PBO 与 nested validation / trial ledger；（2）未来 holdout 隔离与独立 Gatekeeper 尚未落地，且当前 CIFS+da sudo 使 root-owned immutable 声明不成立；（3）Nautilus 2.x/Bybit/1m/tick parity 未完成**。在这些完成前，应保持 `REJECT/UNVERIFIED`，不得宣称已修好旧 58 个月 NO-GO 或存在 alpha。
