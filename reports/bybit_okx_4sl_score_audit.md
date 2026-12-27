# Bybit/OKX 4 笔连续 SL 判分审计

- 审计时间：2026-12-21 UTC（2026-12-22 CST）
- 范围：`BYBIT-DEMO-001_trades.csv` 末尾 4 笔连续 SL 持仓，对照 `OKX-DEMO-001` 信号日志与成交
- 判分记录：[`bybit_okx_4sl_score_records.csv`](./bybit_okx_4sl_score_records.csv)
- 对话摘录：[`docs/session_logs/2026-12-21_bybit_okx_4sl_dialogue.md`](../docs/session_logs/2026-12-21_bybit_okx_4sl_dialogue.md)
- 关联代码：[`v5/strategy/smc_live_trader_logparams.py`](../v5/strategy/smc_live_trader_logparams.py)（`SMCFeatures.compute`、`EvidentialFilter.evaluate`、`on_bar`）

## 结论

先纠正一个前提：**OKX demo 并没有把这 4 笔全部避开**。按真实信号时间对齐，4 笔里 **2 笔是两边都做了且都止损**（SOL LONG、BNB SHORT 09:30），只有中间 **2 笔是 Bybit 独有**（ETH LONG 23:30、BNB SHORT 05:30）。正是这两笔把 OKX demo 的“2 连亏”接成了 Bybit 的“4 连亏”。

Bybit 4 笔连续 SL 合计约 **-225.96 USDT**；OKX demo 实际吃到其中 **SOL -61.93、BNB -20.87** 两笔。

## 4 笔持仓时间线与 OKX 对照

> Bybit CSV 的 `trade_open_utc` 对 SL 记录等于平仓时刻（4 笔都是 0 秒），不能当真实开仓时间。下表信号时间由 Bybit 公共 15m K 线与仓库同款 `SMCFeatures` 反推，并用入场价/SL 距离验证。

| Bybit 亏损 | 信号时间（UTC / 北京时间） | Bybit 入场→平仓 | Bybit realizedPnl | OKX demo 同信号情况 |
|---|---|---|---|---|
| SOL LONG | 12-19 12:00 / 20:00 | 60.41 → 60.00 | -58.341512 | **也做了**：OKX-DEMO-001 #16，入场 60.38，平仓 59.95，-61.9284，同样 SL |
| ETH LONG | 12-19 23:30 / 12-20 07:30 | 1560.98 → 1551.78 | -58.255094 | **没做**：OKX 日志 `Score=75, u=0.231, C=0.333, Gate Passed: False` |
| BNB SHORT | 12-20 05:30 / 13:30 | 448.90 → 451.17 | -53.514590 | **没做**：OKX 日志 `Score=85, u=0.214, C=0.300, Gate Passed: False` |
| BNB SHORT | 12-20 09:30 / 17:30 | 450.40 → 452.82 | -55.844811 | **也做了**：OKX-DEMO-001 #17，入场 450.60，SL 452.85，平仓 13:10，-20.8747，同样 SL |

## 同标的跨交易所判分差异

策略每个实例只读**本交易所**的 15m K 线；评分是本交易所 OHLCV 的离散函数：

| 项 | 条件 | 分值 |
|---|---|---:|
| 趋势 | `c > EMA20 > EMA50` 且 `c > EMA96`（空头反之） | 30 |
| 成交量放大 | `vol / 近20根均量 > 1.30` 且实体 `> 0.30 × 振幅` | 25 |
| CLV | `((c-l)-(h-c))/(h-l) > 0.35`（空头 `< -0.35`） | 15 |
| ATR 状态 | `ATR14 / ATR50 ∈ [0.45, 2.00]` | 15 |
| 回踩 | 多头 `|low-EMA20|/ATR14 < 0.5`；空头 `|high-EMA20|/ATR14 < 0.5` | 15 |

门控条件（`EvidentialFilter.evaluate`）：

```text
passed = (u <= 0.30) and (C < 0.30) and (max(b_bull, b_bear) >= 0.50)
```

注意 `C < 0.30` 是**严格小于**。证据冲突度可写成：

\[
C = \frac{2 \min(score_{long}, score_{short})}{score_{long} + score_{short}}
\]

- 主方向 100、反向 15：`C = 0.261`，通过
- 主方向 85、反向 15：`C = 0.300`，不满足 `< 0.300`，拒绝
- 主方向 75、反向 15：`C = 0.333`，拒绝

### ETH 12-19 23:15 那根 K 线

| 指标 | OKX | Bybit |
|---|---:|---:|
| Open | 1561.13 | 1560.97 |
| High | 1563.79 | 1563.75 |
| Low | 1558.40 | 1558.19 |
| Close | 1563.04 | 1562.82 |
| `vol_ratio` | ≈ 0.80 | ≈ 1.46 |
| ATR14 | 6.220 | 6.134 |
| 评分 | 75（OKX 实盘日志） | 100（Bybit 公共 K 线重建） |
| 门控 | `Gate Passed: False` | `C=0.261`，通过 |

价格只差不到 0.02%，但两家交易所的成交量分布不同：OKX 当前量只有自身近 20 根均量的 0.80 倍，Bybit 是 1.46 倍。成交量这一项 25 分直接决定 OKX 为 75、Bybit 为 100。

成交量字段单位不同（OKX 合约张数 vs Bybit 币量）不是主因：`vol_ratio` 除以同交易所过去 20 根均值，固定合约乘数会约掉；真正差异是两家交易所订单簿、做市商、资金费率、强平/止损单流与指数成分不同，导致同一 15m 的成交量分布不同。

### BNB 12-20 05:15 那根 K 线

- OKX 实盘日志：`Score=85, u=0.214, C=0.300, Gate Passed: False`
- Bybit 公共 K 线重建：`Score=100, C≈0.261`，通过

两者只差一个 15 分子条件，但 `C=0.300` 正好压在严格阈值上，因此 OKX 拒绝、Bybit 通过。

## 数据与证据限制

1. **OKX 侧为实盘日志直接证据**：OKX-DEMO-001 容器日志逐条确认了 12-19 23:30、12-20 05:30 的 `Gate Passed: False`，以及 12-19 12:00、12-20 09:30 的 `Gate Passed: True`。
2. **Bybit 侧为公共 K 线重建**：Korea snapshot 的 `/analytics` 上游返回 `bybit 401`（HTTP 502），取不到历史信号日志；Bybit 信号时间/评分由仓库同款 `SMCFeatures` + Bybit 公共 15m K 线重建。
3. **SL 距离校验**（4/4 吻合并验证了 Bybit 信号 K 线）：
   - SOL：Bybit ATR≈0.272 → `1.5×ATR≈0.408`，60.41 - 60.00 = 0.41
   - ETH：ATR≈6.134 → `1.5×ATR≈9.20`，1560.98 - 1551.78 = 9.20
   - BNB 05:30：ATR≈1.205，SL 取 `0.5%` 下限≈2.24，448.90 + 2.24 ≈ 451.17
   - BNB 09:30：ATR≈1.152，SL 下限≈2.25，450.40 + 2.25 ≈ 452.65，滑点到 452.82
4. **Bybit CSV 时间戳**：SL 行的 `trade_open_utc == trade_close_utc`，是上游 closed-pnl 字段/快照映射造成的表观现象，不代表真实持仓时长为 0。
5. **OKX 公共 REST 15m K 线与实盘 Nautilus bar 可能有细微聚合差异**；涉及 OKX 开仓决策时以实盘日志 score/gate 为准。

## 为什么没有触发 3 连亏熔断

仓库 `v5/strategy/smc_live_trader_logparams.py` 中 `consec_losses` 是**每个标的策略实例独立计数**；4 笔分布在 SOL / ETH / BNB / BNB，最多只有 BNB 连亏 2 次，`max_loss_streak=3` 不会触发。
