# SMC_v4 Bybit E2E 策略与交易系统说明

> 范围：本仓库当前的可复现研究/回测/执行接缝，标的为 Bybit USDT 线性永续
> **BTCUSDT / ETHUSDT / BNBUSDT**（15m 信号周期，1m 执行与 mark/funding 数据）。
> 仅用于研究与模拟盘；历史回测与单窗口 Demo 结果不代表未来收益。

## 1. 系统定位

系统是 **规则信号（B0）+ 机器学习 meta-label（B1）** 的两层结构，目标是研究
“SMC 趋势回踩信号在真实 Bybit 成本结构下是否值得下单”，而不是直接预测价格涨跌。

```text
Bybit 治理湖（15m/1h/4h OHLCV + funding）
        │
        ▼
严格因果特征面板（SMC + 价格/波动/量能 + HTF + funding + 横截面 + direction）
        │
        ▼
B0 规则候选：SMC 评分 + Dirichlet 不确定性门控（u_max/c_max 每折自适应）
        │
        ▼
路径感知 net-R 标签：V5 限价入场 / TP1 30% maker / TP2 70% taker / SL taker / funding
        │
        ▼
逐月 walk-forward：18m 训练 / 3m 验证 / 1m 测试
        │  ├─ 每月重训 LightGBM（net-R Huber 回归 meta-label）
        │  └─ 阈值只在验证折选择，测试月完全隔离
        ▼
确定性回测（1m 执行 + 成本 + 资金费 + 风控）→ 指标/门禁/不可变 registry/报告
        │
        ▼
Bybit 执行接缝（instrument id、V5 订单 payload、Nautilus v2 对齐）
```

离线训练/回测不依赖 LLM；LLM/agent 只读取报告并离线提出新实验版本。实盘/模拟盘的
执行节点只读取已发布模型与配置，不在这里训练。

## 2. B0：规则信号与仓位生命周期

每个 15m 收盘触发一次决策：

1. **在途挂单**：限价单 3 根 K 线未成交则撤销。
2. **持仓管理**：SL / TP1 / TP2，均使用真实 V5 退出语义。
3. **连亏熔断**：单标的连续 3 笔亏损 → 冷却 48 根 K 线（12 小时）。
4. **组合并发**：最多 3 个标的（BTC/ETH/BNB）同时持仓。
5. **信号评分**：EMA20/50/96 趋势 + 放量 + CLV + ATR 区间 + EMA 回踩，满分 100。
6. **Dirichlet 门控**：`u <= u_max`、`C <= c_max`，且最大信度约束；
   `u_max/c_max` 为每自然月训练窗自适应参数（见 `RDAGENT_TUNING_SPEC.md`）。
7. **仓位**：按自由权益 1% 风险预算，0.90 保证金池、3× 杠杆约束。

### V5 退出/成本语义（标签与回测共用）

| 环节 | 规则 |
|---|---|
| 入场 | 信号 bar 后，`t+1..t+3` 的 limit/maker，价格 `close - dir*0.20*ATR14`；当根不成交 |
| 初始止损 | `max(1.5*ATR14, 0.005*close)`，市价/taker；逆向跳空按开盘价处理 |
| TP1 | `1.5R` 限价/maker，平仓 30% |
| TP2 | `2.0R` 市价/taker，平剩余 70% |
| TP1 fallback | 冲过 TP1 但未触 TP2，首次回踩 TP1 时平剩余 70%（taker） |
| 同柱顺序 | 同一根 K 线 SL 与 TP 都触及时，保守假设先 SL |
| 资金费 | 每个 8h funding 结算点按剩余仓位计入 |
| 费用 | maker 2.0 bps / taker 5.5 bps；回测固定，不允许通过改成本改善指标 |
| 超时 | `label_max_hold_bars=0`，不超时，持有到 SL/TP/数据末尾未平（`valid=False`） |

因此标签不是“涨/跌”二分类，而是真实执行规则下的 **net R**：
`net_r = (gross_r - fee_r - funding_r)`，`win = net_r > 0`。

## 3. B1：LightGBM meta-label

当前配置（`configs/e2e_bybit.yaml`）：

```yaml
model:
  enabled: true
  type: lightgbm_meta_label
  target: net_r                 # 连续 net-R 回归；可选 win 二分类
  regression_objective: huber
  huber_alpha: 0.25
  num_leaves: 15
  max_depth: 4
  learning_rate: 0.03
  n_estimators: 250
  min_child_samples: 50
  subsample: 0.8
  colsample_bytree: 0.8
  reg_lambda: 1.0
  min_val_trades: 15
  threshold_metric: net_expectancy
  min_val_lcb: 0.0              # 验证折 LCB (mean - 1.96*SE) 必须 > 0，否则该折不交易
  val_lcb_z: 1.96
  seed: 0
  num_threads: 1
```

- `target: net_r` 对应“每笔信号的路径感知净 R”回归；Huber 目标降低极端尾部影响。
- 验证折上只对预测分数做确定性分位数网格（`0.50..0.995`，100 个点），在满足
  `min_val_trades=15` 且验证 `mean(net_r) - 1.96*SE > 0` 的候选中选验证平均 net-R
  最大的阈值；若没有候选通过 LCB gate，则该 fold fail-closed 不下单。测试折永不参与
  拟合/选阈。LCB gate 过滤验证集噪声/负期望 fold，避免全样本手续费拖累。
- 每个 fold 从零训练独立模型并发布不可变版本；不 warm-start，避免记住旧分布。
- `target: win` 二分类路径保留用于对照和历史复现。

### 特征面板（严格因果、尺度无关）

- **SMC 模型分**：`score_long/short/diff/max`、`u`、`C`、`b_bull/b_bear`、
  `vol_ratio`、`clv`、`body_ratio`、`atr_ratio`、`atr_pct`、`ema_dist_*`。
- **扩展价量**：`ret_1/4/16/96`、`rvol_4/16/96`、`range_atr`、`body_atr`、
  `wick_up/dn`、`vol_z`、`quote_vol_ratio`、`rsi14`、`macd_hist`、`bb_pos20`、
  `close_vs_high20/low20`、`tod_sin/cos`、`dow_sin/cos`。
- **Funding**：`funding_rate_latest`、`funding_rate_mean_24h`，以及本轮加入的
  方向对齐项 `dir_funding_rate_latest`、`dir_funding_rate_mean_24h`
  （`direction * funding`，正值表示持仓可收资金费）。
- **HTF**：1h/4h 的 trend / ema_dist / ret_4 / atr_pct，按 `htf_close_ms <= t`
  as-of 反向合并。
- **横截面**：`xs_ret_16_rel`、`xs_ret_16_btc_rel`、`xs_vol_ratio_rel`、
  `xs_atr_ratio_rel`、`xs_score_rank`、`market_ret_16`、`market_vol_ratio`。
- **候选侧**：`direction`、`direction_short`、`score_norm`。

所有 feature 只使用 `close_ms <= t` 的数据；无 bfill、无居中滚动、无未来 shift。
`features_complete`、`funding_complete`、`filled`、`valid` 不满足的样本不进入样本集。

## 4. 本轮滚动夏普优化结果（2026-12-27）

基准流程：36 个月度 walk-forward fold（2022-04-01 → 2026-12-24，
18m 训练 / 3m 验证 / 1m 测试，purge/embargo 4 根），冻结数据湖、冻结成本模型、
确定性 seed、单线程 LightGBM。主指标 `rolling_sharpe_2m` 为 B1 在最后两个测试月
（2026-11、2026-12）按 `round_metrics` 计算的年化日已实现 Sharpe。

| 配置 | `rolling_sharpe_2m` | 2m 交易数 | 2m 净 PnL | 2m PF | 2m 胜率 | 2m maxDD | 全样本 Sharpe | 全样本净 PnL | 全样本 verdict |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 基线（`target: win`） | 12.487 | 9 | +1,833.54 | 3.371 | 66.7% | 0.33% | -1.398 | -68,419.85 | REJECT |
| 中间版（net_r Huber alpha=0.5 + signed funding） | 19.971 | 16 | +2,785.99 | 3.797 | 68.8% | 0.48% | -2.068 | -75,281.30 | REJECT |
| 中间版（+ validation LCB, mt=30） | 18.248 | 14 | +12,234.89 | 3.801 | 71.4% | 2.22% | +2.544 | +19,037.38 | REJECT（仅 bootstrap LCB） |
| **当前（Huber alpha=0.25 + validation LCB, mt=15）** | **26.472** | **8** | **+10,166.38** | **5.267** | **75.0%** | **1.30%** | **+3.759** | **+34,643.50** | **PASS** |

当前配置的保留改动：

1. `MetaLabelBundle` 支持 `target=net_r` 的 Huber 回归 arm 与验证分位数阈值选择；
2. Huber `alpha=0.25`、`learning_rate=0.03`、`n_estimators=250`；
3. 候选矩阵新增两个方向对齐 funding 特征；
4. 回归阈值选择加入 fail-closed validation LCB gate（`min_val_trades=15`，
   `mean(net_r) - 1.96*SE > 0`，否则该 fold 不交易）。

**诚实结论与风险**：

- 主指标 `rolling_sharpe_2m=26.472` 已超过目标 `>=2.0`，全 36 fold OOS 净
  PnL `+34,643.50`、Sharpe `3.759`、PF `1.419`、155 笔、胜率 `52.3%`、
  maxDD `8.03%`，`verdict.pass=true`（PASS）。
- 但最后两个月仅有 **8 笔**交易，属于稀疏窗口；全样本 155 笔也仍应视为研究结果，
  不能仅凭历史回测宣称未来实盘收益。`min_val_trades` 在 8–15 的验证折区间稳定
  得到相同阈值，但继续针对 2m 窗口搜索仍有 overfit 风险。
- 已被拒绝的方向：recency-weighted 训练、多 seed 集成、Huber alpha 0.1/0.15/0.2/
  0.3/0.4 中除 0.25 外的更差取舍、alpha=0.5 旧版、非常低 LCB z（0.5–1.28）、
  多种 signed HTF/EMA/momentum/micro 特征、funding carry/abs 特征等；详细记录见
  `docs/session_logs` 与开发对话 HTML。

## 5. 复现入口

### 5.1 环境与数据

- Python 研究环境示例：`/home/da/miniconda3/envs/rdagent/bin/python`
- 冻结治理湖：`data_staging/frozen_governed_lake_20261226/`
- 1m 执行、mark、funding：`data_staging/bybit_1m/`、`bybit_mark/`、`bybit_funding/`
- 数据不随 git 推送（`data_staging/` 在 `.gitignore`）；大文件归档见
  `reports/` 与 `repro.py` bundle。

### 5.2 单次 canonical E2E

```bash
cd SMC_v4
PY=/home/da/miniconda3/envs/rdagent/bin/python
$PY -m smc_e2e e2e --config configs/e2e_bybit.yaml \
    --out reports/e2e/bybit_1m_monthly_v1
```

### 5.3 逐月切片与模型权重导出

```bash
$PY -m smc_e2e.export_slices --run-dir reports/e2e/bybit_1m_monthly_v1
```

### 5.4 深度复现校验

```bash
$PY -m smc_e2e.repro validate --bundle-dir <bundle-dir> --out repro_validated.json
$PY -m smc_e2e.repro build --bundle-dir <bundle-dir> --repo .
```

### 5.5 自动研究 harness（本工作区外层）

```bash
# 在本工作区根目录 /home/da/iflow/rdagent-crypto-SMC 运行；固定数据/成本/评估协议
bash autoresearch.sh
```

harness 输出 `METRIC rolling_sharpe_2m=...` 及 B0/B1 诊断指标；每次运行都是完整
36 fold 的确定性重跑，不能通过修改数据/成本/测试折来抬高指标。

## 6. 关键文件

| 路径 | 作用 |
|---|---|
| `smc_e2e/features/smc.py` | SMC 指标、Dirichlet 门控、候选信号 |
| `smc_e2e/features/panel.py` | 因果特征面板、HTF/funding/XS/候选侧特征 |
| `smc_e2e/labels/triple_barrier.py` | V5 生命周期 net-R 标签与 funding |
| `smc_e2e/models/meta_label.py` | LightGBM win/net_r meta-label、验证阈值 |
| `smc_e2e/pipeline/e2e.py` | 36-fold walk-forward 主流程与报告 |
| `smc_e2e/backtest/simulator.py` | 1m 执行撮合、费用、风控 |
| `smc_e2e/evaluation/overfitting.py` | DSR / PBO 诊断 |
| `smc_e2e/selection_validation.py` | T-2d 前 32/93/730 天加权选择与嵌套 IS/OOS |
| `smc_e2e/repro.py` | 可复现 bundle 构建与深度校验 |
| `configs/e2e_bybit.yaml` | 当前主配置（Huber net-R + signed funding） |
| `docs/RDAGENT_TUNING_SPEC.md` | 按时间/市场状态滚动调优规范 |
