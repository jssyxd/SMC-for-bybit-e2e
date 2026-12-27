# SMC v4 Bybit E2E run #9 — live deployment (Bybit demo, NautilusTrader 1.221)

部署目标：把工作区 `autoresearch` 保留的 **run #9**（全 36 fold OOS 正收益 + PASS）
策略部署到 Bybit Demo（testnet）账户 `bybit1`，由 NautilusTrader 实时事件引擎
管理订单与持仓。旧 SMC v5 交易栈已完成撤单/平仓确认并从 VPS 卸载。

## 1. 部署架构

| 层 | 位置 / 实现 |
|---|---|
| 运行节点 | VPS `root@168.93.224.251`，systemd `smc-v4-live.service` |
| Python / 引擎 | `/opt/smc-v4-live-venv`，`nautilus_trader==1.221.0`，Python 3.13 |
| 策略代码 | `/opt/smc-v4-live/live/bybit_smc_v4_live.py` + `/opt/smc-v4-live/smc_e2e/` |
| 模型 | `/opt/smc-v4-live/model/fold_35/{model.txt,metadata.json,live_params.json}` |
| 配置 | `/opt/smc-v4-live/configs/e2e_bybit.yaml`（run #9 参数） |
| 凭据 | `/opt/smc-v4-live/.env`（`chmod 600`，仅 VPS 本地；不入仓库） |
| 运行日志 | `/opt/smc-v4-live/logs/{strategy.log,runtime_state.json}` + journald |
| 账户 | Bybit Demo / Unified Trading，`BYBIT_BASE_URL=https://api-demo.bybit.com` |

启动/检查命令（VPS）：

```bash
systemctl status smc-v4-live.service
journalctl -u smc-v4-live -f
tail -f /opt/smc-v4-live/logs/strategy.log
cat /opt/smc-v4-live/logs/runtime_state.json
```

> 凭据只从 VPS 的 `.env` 读取，仓库/文档/HTML 不含真实 API key、secret、VPS 密码。

## 2. run #9 策略与参数

候选来源：SMC v4 联合信号（15m BTC/ETH/BNB 线性永续，多周期 1h/4h、funding、
横截面与时间特征）；候选经 LightGBM **net-R Huber 回归**打分，预测 `net_r >=`
验证折阈值才允许下单。

```yaml
universe: [BTCUSDT, ETHUSDT, BNBUSDT]     # 15m, linear perpetual
model:
  target: net_r
  regression_objective: huber
  huber_alpha: 0.25
  learning_rate: 0.03
  n_estimators: 250
  num_leaves: 15
  max_depth: 4
  min_child_samples: 50
  subsample: 0.8
  colsample_bytree: 0.8
  reg_lambda: 1.0
  min_val_trades: 15
  min_val_lcb: 0.0            # fail-closed validation LCB gate
  val_lcb_z: 1.96
  seed: 0
  num_threads: 1
strategy:
  # 固定 V5 生命周期几何
  entry_offset_atr: 0.20
  sl_atr_mult: 1.5
  sl_floor_pct: 0.005
  tp1_r: 1.5
  tp2_r: 2.0
  tp1_fraction: 0.30
  tp1_fallback: true
  max_belief_min: 0.50
  min_score: {BTCUSDT: 60, ETHUSDT: 60, BNBUSDT: 60}
  max_pending_bars: 3
risk:
  risk_pct: 0.01
  pool_margin: 0.90
  leverage: 3.0
  max_concurrent_positions: 3
  max_loss_streak: 3
  cooldown_bars: 48
```

当前部署的 fold 35（2026-12 test 月）选取的 gate / 阈值：

- `gate_u_max = 0.25`
- `gate_c_max = 0.35`
- `min_belief = 0.50`
- `threshold = -0.1419791217543961`（验证折预测 net-R 分位数阈值；验证折 19 笔，
  `val_net_expectancy=0.7231`）
- 模型特征：60 列，含方向对齐 funding 特征 `dir_funding_rate_latest`、
  `dir_funding_rate_mean_24h`（`model/fold_35/metadata.json`）

执行生命周期（V5 对齐）：

1. 信号 15m 收盘后，挂被动限价单：`close - dir * 0.20 * ATR14`，GTC/Limit，
   连续 3 根后续 15m 未成交则撤单；
2. 成交后挂 reduce-only 原生止损 `STOP_MARKET`（`max(1.5*ATR, 0.5%*close)`）；
3. TP1 `1.5R` 限价 maker 平 30%，TP2 `2.0R` 市价 taker 平 70%；
4. TP1 成交后若价格越过 TP1 未到 TP2，首次回踩 TP1 平剩余 70%（taker fallback）；
5. 同一标的连续 3 笔止损 → 冷却 48 根 15m（12h）；最多 3 个并发仓位；
6. 每次 15m 新收盘重算因果特征面板和 LightGBM 预测，非新 K 线不重复下单。

部署前离线验证（run #9）：36 fold OOS 155 笔、胜率 52.26%、净 PnL
`+34,643.50`、PF `1.419`、Sharpe `+3.759`、maxDD `8.03%`、`verdict.pass=true`；
近 2 个月滚动 Sharpe `26.472`（8 笔，净 `+10,166.38`，PF `5.267`）。近 2m 仅 8 笔，
属于稀疏窗口；实盘/Demo 表现不代表未来收益。

## 3. 旧 VPS SMC v5 与 run #9 的差异

旧运行栈（部署前）：`smc-v5-live.service` + `/opt/smc-v5-src/live/bybit_smc_v5_live.py`
+ `/opt/smc-v5-live-venv`（NautilusTrader 1.221）。已停止、禁用、撤单/平仓确认
（部署前 runtime 显示 active_positions=0、active_orders=0，账户净值约 4,939.83 USDT），
并移除旧目录、旧 venv、旧 systemd/nginx 配置和旧日志。

| 维度 | 旧 SMC v5 实盘 | 新 run #9（本次部署） |
|---|---|---|
| 信号模型 | 纯 SMC 规则 + 证据门控；`extra_filter: none`，无 LightGBM | SMC v4 候选 + **LightGBM net-R Huber 回归** meta-label（60 特征） |
| 标签/目标 | 规则直接交易，无 ML 分数 | 训练标签为路径感知净 R（含 SL/TP/funding/费用），预测 `net_r` |
| 阈值/门控 | `u_max=0.30`, `c_max=0.30`, `min_belief=0.50`, `min_score=60`；无 ML 阈值 | fold35：`u_max=0.25`, `c_max=0.35`, `min_belief=0.50`, `min_score=60`；`pred_net_r >= -0.141979` |
| 验证防过拟合 | 无 ML 验证折 LCB | 每 fold 验证分位数阈值 + fail-closed validation LCB gate（`min_val_trades=15`, `mean-1.96*SE>0`） |
| 特征 | SMC geometry/evidence 为主 | SMC + 额外 22 个尺度无关特征 + 2 funding + 1h/4h HTF 8 + 横截面 7 + 方向对齐 funding/候选特征 |
| 资金费率 | 仅在执行生命周期计费 | 特征层显式加入 `funding_rate_latest/mean_24h` 及方向对齐 `dir_funding_*`，同时执行计费 |
| 风险/杠杆 | `risk_pct=1%`, `leverage=1.0`, `pool_margin` 逻辑来自旧 v5 | 同 `risk_pct=1%`，`pool_margin=0.90`, `leverage=3.0`（保证金上限更宽；风险预算仍按 1% 权益） |
| 并发/冷却 | max 3，3 连亏/48 bar | 相同：max 3，3 连亏/48 bar |
| 执行几何 | entry 0.20 ATR、SL 1.5ATR/0.5%、TP1 1.5R 30%、TP2 2.0R market、TP1 fallback | 相同 V5 生命周期；NautilusTrader Bybit Demo 执行 |
| 目标账户 | 旧 Bybit Demo 账户（~4,939.8 USDT，已撤单平仓/卸载） | 新 Bybit Demo `bybit1` 账户（~999.36 USDT） |
| 运行状态 | 旧 `smc-v5-live` 已停止并卸载 | 新 `smc-v4-live.service` 已启用运行，实时刷新 15m 特征 |

简而言之：**新版本不是简单改阈值，而是把 SMC 规则候选接上 net-R Huber 回归
LightGBM 元标签与验证 LCB fail-closed gate；执行几何/风控沿用 V5 设计，但新增
funding/HTF/横截面特征，并用 fold35 的预测阈值过滤候选。**

## 4. 文件清单

- `live/bybit_smc_v4_live.py`：NautilusTrader 1.221 live 策略与 Bybit Demo
  执行/生命周期管理（entry、SL、TP1、TP2、fallback、冷却、runtime_state）。
- `smc_e2e/live/features.py`：Bybit 公共 REST 拉取 15m/1h/4h + funding，调用同一
  因果 `build_panel`/`build_candidate_matrix` 生成 60 列特征。
- `smc_e2e/features/panel.py`：支持在线传入内存 HTF bars（不改变离线研究路径）。
- `deploy/live_run9/{model.txt,metadata.json,live_params.json}`：模型与 fold35 阈值
  参数副本（本仓库可复现；VPS 安装路径 `/opt/smc-v4-live/model/fold_35/`）。
- `configs/e2e_bybit.yaml`：run #9 研究/实盘共享策略、模型、风控配置。

## 5. 运维注意

- Bybit Demo public stream 在 NautilusTrader 1.221 默认为 `stream-demo.bybit.com`
  会返回 404，因此 live 脚本把公开行情 WS 指向 `wss://stream.bybit.com/v5/public/linear`；
- Bybit Demo 不支持 asset coin-info / fee-rate 接口，live 脚本用公开
  `/v5/market/instruments-info` 加载三个线性永续，并显式使用已验证的
  maker `0.0002` / taker `0.00055` 费率；
- 公共行情 REST 请求带顺序间隔与 retCode `10006`（rate limit）指数退避重试；
  `BAR_EVAL` 失败不会更新 `last_eval_bar_ms`，下一轮 5s tick 自动重试；
- 日志/状态在 `/opt/smc-v4-live/logs/`，不包含 API 密钥；
- 若需停手：`systemctl stop smc-v4-live`，并在 Bybit Demo 账户检查
  `/v5/position/list`、`/v5/order/realtime` 后撤单/平仓。
