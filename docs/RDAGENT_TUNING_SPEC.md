# RD-Agent 风格滚动调优规范（不同时间 / 不同市场状态）

本文规定 SMC_v4 Bybit E2E 在本工作区中“何时重训、用哪些时间窗、如何按市场状态
自适应、哪些东西禁止调”的规范。目标是防止把单月偶然性拟合进模型，并保证任何
结果都能追溯到数据、配置、fold、模型权重和逐笔账本。

## 1. 总原则

1. **因果性优先**：特征只能使用 `close_ms <= t` 的数据；标签成熟后才进入训练/验证；
   测试月永远不参与拟合、选阈值、选 gate。
2. **时间上滚动、空间上分折**：按月 walk-forward，每个月都是新的 out-of-sample
   测试月；不允许用未来月份回填历史决策。
3. **时间窗分层加权**：近端行情权重更高，但远端数据不归零；最近 2 天完全排除。
4. **市场状态靠特征与逐折参数表达**，不是人工写死“牛/熊/震荡”标签；由模型和
   验证选择在当前状态下的参数与阈值。
5. **保护块不可动**：`gate_tuning` 网格/目标、风险、成本、universe、holdout、
   Gatekeeper 策略不允许代理人随意修改。
6. **每次实验只改一个连贯假设**，先在缓存 fold 上快速筛查，只有在完整 harness
   中改善主指标且通过校验才 keep；失败即 discard。
7. **报告双面结果**：必须同时报告近 2 个月滚动指标和全 36 fold OOS 指标，禁止用
   稀疏近端窗口掩盖全样本退化。

## 2. 滚动时间结构

配置来源：`configs/e2e_bybit.yaml` 的 `walkforward` 与 `selection_validation`。

### 2.1 月度 walk-forward（模型层）

```yaml
walkforward:
  start: "2022-04-01"
  end: "2026-12-24"
  train_months: 18
  val_months: 3
  test_months: 1
  step_months: 1
  purge_bars: 4
  embargo_bars: 4
```

- 每个自然月产生一个 fold：前 **18 个月**训练 LightGBM，接着 **3 个月**验证
  选预测阈值，最后 **1 个月**做 OOS 测试。
- 步长 1 个月，逐月向前滑动；每个 fold 独立训练、独立选阈值、发布不可变版本
  `fold_XX`（`registry.publish` 校验 `config_hash`，同名不同内容报错）。
- 训练/验证样本必须有已成熟标签：
  `outcome_close_ms <= cutoff - (purge_bars + embargo_bars) * 15m`，且
  `filled & valid & features_complete & funding_complete`。
- 测试月只用于最终 OOS 评估，不参与任何参数、特征、阈值、gate 选择。

### 2.2 Gate 参数的自适应选择（按时间窗加权）

`u_max`（不确定性上限）与 `c_max`（信度上限）不是固定常量，而是每个自然月
由训练窗重选：

```yaml
gate_tuning:
  u_max_grid: [0.20, 0.25, 0.30, 0.35, 0.40, 0.45]
  c_max_grid: [0.15, 0.20, 0.25, 0.30, 0.35]
  min_trades: 20
  objective: net_lcb
  lcb_z: 1.96

selection_validation:
  exclude_recent_days: 2
  window1: [T-32d,  T-2d)   weight 1.0   # 近 1 个月
  window2: [T-93d,  T-33d)  weight 0.5   # 约 1-3 个月前
  window3: [T-730d, T-2d)   weight 0.2   # 近 2 年，覆盖前两窗
  is_end_day: 15            # UTC 1..15 日 = IS；16..月末 = OOS
  pbo_blocks: 8
```

- **T 为当前 fold 的测试月开始**；所有窗口严格结束于 `T-2d`：
  最近 2 天永不参与选择。
- 三个窗口是**叠加（additive）**关系，不是互斥：
  - T-30d 内权重：`1.0 + 0.2 = 1.2`
  - 30–90d：`0.5 + 0.2 = 0.7`
  - 90–730d：`0.2`
- 每个窗口内再按自然月切 **IS（UTC 1–15 日）/ OOS（16–月末）**：
  - gate 网格选择只用加权 IS 行，目标 `net_lcb`（均值的 1.96σ 下界），至少 20 笔；
  - inner OOS 行用于 nested validation 与 DSR/PBO 诊断，不参与选参；
  - 外层测试月永远不进入选择。
- 这套权重只用于 **gate 参数选择**，当前 LightGBM 训练仍使用 18m 等权训练窗。
  本工作区曾测试 recency-weighted LightGBM（直接给训练样本加权），完整 harness
  结果较差且属于稀疏 2 个月过拟合风险，已 discard。

## 3. 不同市场状态如何被表达

这里没有用单一“市场状态”标签或单独状态切换模型，而是三层自适应：

| 层级 | 机制 | 作用 |
|---|---|---|
| 特征层 | 趋势/波动/量能/HTF/funding/横截面 | 让模型在每个时点看到当前波动率、趋势、资金费率、跨标的强弱 |
| Gate 层 | 每月用 T-2d 前 32/93/730d 加权窗口选 `u_max/c_max` | 不同市场状态下信噪比不同，自适应放宽/收紧候选 envelope |
| 模型层 | 每月 18m 训练、3m 验证选阈值、1m OOS 测试 | 月度重训吸收制度变化，但不依赖单月；完整全量重训，不做 warm-start |
| 风控层 | 单标的 3 连亏 → 48 bar（12h）冷却；可选日亏/kill-switch 默认关闭 | 对连续错误状态做保守停手，不改变方向判断或加仓 |

### 市场状态的典型识别信号（全部因果）

- **趋势状态**：`ema_dist_fast/slow/trend`、`htf_1h_trend`、`htf_4h_trend`、
  `htf_*_ema_dist`、`ret_4/16/96`、`macd_hist`。
- **波动状态**：`atr_pct`、`atr_ratio`、`range_atr`、`body_atr`、
  `htf_*_atr_pct`、`bb_pos20`。
- **流动/量能状态**：`vol_ratio`、`rvol_*`、`vol_z`、`quote_vol_ratio`、
  `xs_vol_ratio_rel`、`market_vol_ratio`。
- **资金费率/拥挤状态**：`funding_rate_latest`、`funding_rate_mean_24h`、
  以及当前保留的方向对齐特征 `dir_funding_rate_latest`、
  `dir_funding_rate_mean_24h`（`direction * funding`）。
- **横截面状态**：`xs_score_rank`、`xs_ret_16_rel`、`xs_ret_16_btc_rel`、
  `xs_atr_ratio_rel`、`market_ret_16`。

这些信号不是人工打分后硬切 regime，而是进入同一因果特征矩阵，由每月独立模型
与验证阈值学习“当前状态下哪些结构值得下单”。

## 4. 何时训练 / 何时重训 / 在哪里训练

- **研究/回测训练**：本地 CPU 或 Kaggle（可复现归档），每个 fold 训练一个
  LightGBM（当前 250 棵树、深度 4、单线程、确定性 seed），不做增量 warm-start。
- **生产等价节奏**：每月月初、用 T-2d 之前的数据完成重训 → 发布不可变模型版本
  → VPS 只读加载/热更新。VPS（1 核 1G 执行节点）不训练，避免 CPU/内存挤占交易
  进程。
- **模型不可变**：版本 id 与 `config_hash`、feature schema、阈值和 registry
  manifest 绑定；不能原地覆盖已发布版本。
- **决策使用**：实盘执行层用已发布模型 + 冻结规则 + 每折 gate 参数产生候选；
  不会因为前一笔输赢改变方向或仓位大小；只有连续亏损冷却等风控状态。

## 5. 优化协议（本工作区实际操作）

本工作区对外层 harness `autoresearch.sh` 的固定协议：

- 主指标：`rolling_sharpe_2m` = B1 模型门控臂在最后两个测试月
  （2026-11 + 2026-12）`round_metrics` 的年化 Sharpe。
- 固定项：数据湖、时间范围、36 fold、成本、初始权益、purge/embargo、测试折。
- 优化面：策略/特征/标签/meta-label 模型结构、训练参数、验证阈值逻辑、gate 选择。
- 禁止：改 holdout、看测试折后再调参、改成本假设、把评估窗口改宽/改窄、用未来
  数据、跳过 GATE 或治理校验。
- 流程：
  1. 先读编码/笔记，确认基线；
  2. 每次一个假设，先在小脚本缓存 fold 上屏幕；
  3. 有希望才跑完整 `run_experiment`；记录 primary + 2m 交易数/净 PnL/PF/胜率/
     maxDD + 全 36 fold Sharpe/净 PnL + verdict；
  4. 主指标改善且不违反保护项才 keep；否则 discard；失败/崩溃记录原因；
  5. 保留实验在 keep 时提交（或保留 worktree diff）；notes 记录已拒绝方向，避免
     重复搜索。

### 当前已接受的改动链（run #1 → #9）

| run | 改动 | `rolling_sharpe_2m` | 全样本 Sharpe | 结论 |
|---|---|---:|---:|---|
| #1 | 基线（win 二分类） | 12.487 | -1.398 | baseline |
| #5 | net-R Huber + 验证分位数阈值 | 15.140 | -1.700 | keep |
| #6 | lr 0.05→0.03，树 150→250 | 16.410 | -1.892 | keep |
| #7 | 加 `dir_funding_rate_latest/mean_24h` | 19.971 | -2.068 | keep（过渡） |
| #8 | 加入 validation LCB gate（alpha=0.5，min_val_trades=30） | 18.248 | +2.544（净 +19,037） | keep（全样本转正） |
| #9 | Huber alpha 0.25 + LCB gate（min_val_trades=15） | **26.472** | **+3.759（净 +34,643）** | **keep（当前，全样本 PASS）** |

当前 #9：全 36 fold OOS 155 笔、胜率 52.3%、净 +34,643.50、PF 1.419、maxDD 8.03%、
Sharpe 3.759，`verdict.pass=true`；近 2 个月 8 笔、净 +10,166.38、PF 5.267、
胜率 75.0%、maxDD 1.30%、Sharpe 26.472。低 LCB z（0.5–1.28）、recency-weighted
LightGBM、3-seed 集成、alpha 0.1/0.15/0.2/0.3/0.4 的其它折衷、多种 signed
HTF/EMA/momentum/micro 特征、funding carry/abs 特征与阈值网格变体均被屏幕拒绝或
只保留更差取舍。近 2m 仅 8 笔是稀疏窗口，继续只针对该窗口搜索有 overfit 风险；
后续改动应同时保持全样本 PASS 与 2m Sharpe 高。

## 6. 校验与复现检查清单

任何保留的改动都应至少满足：

- [ ] `python -m pytest tests -q` 全部通过（或项目当前定义的测试集）。
- [ ] `smc_e2e` 配置校验通过，保护块/成本/universe/holdout 未变。
- [ ] 36 fold 完整 harness 成功，输出 `METRIC rolling_sharpe_2m` 与 B0/B1 指标。
- [ ] 同时记录 2m 窗口交易数；交易数过少时标注“稀疏窗口，不宣称 alpha”。
- [ ] 全样本 36 fold 的 Sharpe/净 PnL/verdict 一并记录，禁止隐藏退化。
- [ ] 若改动模型/特征/标签，同步更新文档、配置说明和相关测试。
- [ ] 用 `smc_e2e.repro validate` 或等价校验确认数据/配置/模型/trade ledger 可复现。
- [ ] 对话与命令留档到 `docs/DEVELOPMENT_CONVERSATION.html`（本工作区会话）。

## 7. 一句话总结

**每月滚动：18m 训练 + 3m 验证选阈值 + 1m OOS 测试；gate 参数用 T-2d 前
32/93/730 天（1.0/0.5/0.2 叠加）选；近端适应市场状态、远端防止过拟合；测试月
严格隔离；模型/参数不可变版本化；每次改动同时报告近 2m 与全 36 fold 结果。**
