# Round 3 — 新退出语义 / 非冻结 u_max·c_max / PDF 校准 审计意见（arch-tutorial）

- 范围：只读审计，不修改代码。
- 输入：
  - `/tmp/e2e_scaling_law.txt`（87 页对话提取；重点读 line 2000–2260 确定性闭环/架构、2380–2800 clean-v1/automation/五层与 Bybit 订单/资金费/1m、2940–3080 RDAgent ExperimentSpec、3300–3430 Scaling Law、3490–3780 NautilusTrader 2.x/Nautech、4330–4998 可观测性/证据链）。
  - `SMC_v4/smc_e2e/` 当前实现（branch `e2e-bybit`，含 `config.py`、`features/smc.py`、`features/panel.py`、`labels/triple_barrier.py`、`backtest/simulator.py`、`pipeline/e2e.py`、`models/meta_label.py`、`risk/engine.py`、`execution/bybit.py`、`tests/`、`configs/e2e_bybit.yaml`、`docs/E2E_ARCHITECTURE.md`、`.herd-e2e/E2E_CONTRACT.md`）。
  - `/tmp/smc_v5_auto`（clone 的 `automation/deterministic-research-loop`，HEAD `299e13d`）：`bybit_lab/smc/{params,simulator,data,specs}.py`、`live/{smc_core,bybit_smc_v5_live}.py`、`autoresearch/port_strategy.py`、`ml/{labels,evaluate,gates,dataset,scaling,ledger,contracts,config}.py`。

---

## 0. 结论（先给判断）

1. **方向正确，但不能只改常量/开关**：新需求实质是两件事：
   - `u_max/c_max` 从“基线硬校验”改成“allowlist 研究/模型参数”，同时保持几何/风控/执行语义冻结；当前 `smc_e2e` 的 `validate_config` 和候选生成结构反而是把它们冻结在错误的位置。
   - 退出语义从 v4 的 `TP1 50% 市价 + 保本` 切换到 v5 的 `TP1 1.5R 限价 maker 30% + TP2 2.0R 市价 taker 70% + TP1 fallback (STOP_MARKET trigger=TP1) + 原 SL 不动`。当前 `labels/triple_barrier.py`、`backtest/simulator.py`、`risk/engine.py`、`execution/bybit.py`、`configs/e2e_bybit.yaml`、契约/测试/文档全部仍是旧语义，必须联动重建，不能只改一个 `tp1_fraction`。
2. **V5 live 是最接近新语义的参考，但 V5 simulator/labels/port_strategy 不是**：V5 参考实现里仍有几处与新语义直接冲突或已被 PDF 点名的 fail-open（见 §3），不能直接拷贝为 `smc_e2e` 的标准答案。
3. **当前 `smc_e2e` 的工程基础比上一轮明显改善**（data audit sha256、purge+embargo、`insufficient_val` abstain、gate 收紧、连续 OOS 权益、registry 校验），但仍缺 PDF 校准要求的：独立 Gatekeeper/审计、锁定 holdout、ExperimentSpec/allowlist 边界、Trace/Replay 证据链、NautilusTrader 最终语义权威、真实 funding settlement 账户账本与 1m/TradeTick 成交仿真；这些应作为下一阶段路线，而不是在当前变更中假装已完成。

---

## 1. 新需求 (1)：`u_max`、`c_max` 改为非冻结、可由 ML/自动研究更新

### 1.1 当前 `smc_e2e` 的冲突点（必须修改）

| 位置 | 现状 | 问题 |
|---|---|---|
| `smc_e2e/config.py:72-74,95-96` | `baseline_id` 默认 `v4_1_frozen`；`u_max=0.30,c_max=0.30`；注释把它们与 v4.1 绑定 | 新需求要求 u_max/c_max 不是固定基线；`baseline_id` 可保留作报告/历史对照，但不能决定 u/c 合法性 |
| `config.py:293-318` | `v4_1_frozen` 强制 `u_max=c_max=0.30`、`v4_log_run` 强制 `0.35/0.40`；并且 `frozen_geo` 里还包含 `tp1_fraction=0.50, breakeven_after_tp1=True` | 直接拒绝新需求和新的退出语义；`validate_config` 必须拆成“冻结几何/风控/执行”与“可研究参数”两类 |
| `configs/e2e_bybit.yaml:43,57-65` | `baseline_id: v4_1_frozen`；`tp1_fraction: 0.50`、`breakeven_after_tp1: true`、`u_max/c_max 0.30/0.30` | 配置本身仍是旧世界；应改为新 v5 退出几何 + u/c 作为可更新参数（给出当前默认/种子值，而不是硬编码唯一合法值） |
| `configs/e2e_bybit_v4_logrun.yaml` | 以 0.35/0.40 作为第二个 frozen baseline | 新需求下不应再靠“两个 frozen baseline”表达可搜索空间；可保留为 legacy seed 配置或删除 |
| `smc_e2e/features/smc.py:114-118,168-177` | `gate_passed` 用 u_max/c_max 计算；`build_candidates` 先 `gate` 过滤，只有通过 gate 的候选进入标签/训练 | 这会让 ML 只能在 gate 已通过的样本上学习（selection bias），且 u_max/c_max 改变会改变整个候选池与训练集；无法真正“由 ML/研究更新” |
| `smc_e2e/features/panel.py:34-39` | 模型特征已含 `u,C,b_bull,b_bear` 等 | 特征层已有基础，但入口先 gate 过滤使这些特征分布被截断；应先构建更宽的候选池，再把 gate 作为可学习/可搜索决策，而非前置硬门槛 |
| `tests/test_config.py:20-21,33-36,59-66` | 断言默认值 0.30/0.30、v4_log_run 0.35/0.40、拒绝 `u_max=0.35`、拒绝 `tp1_fraction=0.30` | 全部与新需求冲突；必须改写为“允许 u/c 在合法范围漂移、仍拒绝冻结几何/风控/执行字段漂移” |
| `.herd-e2e/E2E_CONTRACT.md:82,123` | 把 `u_max/c_max` 列在策略默认值/frozen contract 中，gate 公式直接用两值 | 需改为：指标公式不变，但阈值是 per-fold/per-artifact 参数，须记录选择窗口、网格/模型、验证指标和 trial 计数 |
| `docs/E2E_ARCHITECTURE.md:78-80` | Frozen decisions 表把 0.30/0.30 和 0.35/0.40 列为 baseline；实测结果基于旧退出/旧阈值 | 文档必须更新，旧实测结果在退出/阈值变更后不可复用 |

### 1.2 推荐的 `u_max/c_max` 非冻结设计（必须同时满足“可更新 + 受控”）

1. **明确 allowlist 与冻结边界**
   - 允许更新/搜索：`u_max`、`c_max`（并可单独评审是否允许 `min_score`；V5 `autoresearch/0.constitution.md:10-12` 允许 `u_max,c_max,min_score` + meta-label variant/threshold + calibration + position scale，但本次用户文字只点名 `u_max/c_max`，建议先严格限制在这两个 + 模型阈值/权重，`min_score/max_belief_min` 是否放开需显式确认，不做隐含扩权）。
   - 永远冻结：EMA/ATR/vol、pullback、entry offset、SL `max(1.5×ATR14,0.5%)`、TP1/TP2 1.5R/2.0R、TP1 30% limit maker、TP2 70% market taker、SL/fallback stop-market taker、max pending 3、risk 1%、0.90 margin pool、3× leverage、max concurrent 3、3-loss/48-bar cooldown、fees 2.0/5.5 bps、funding 语义、universe BTC/ETH/BNB、15m 周期、Gate 阈值/评估协议/费用模型/Holdout。
   - `validate_config` 应检查 u/c 类型与合理边界（例如 `0 < u_max <= 1`、`0 < c_max < 1`，具体边界由设计评审预注册），拒绝任何冻结字段漂移；不再要求 u/c 等于某个 baseline 常量。
2. **候选池与 gate 解耦（避免 selection bias）**
   - `build_candidates` 不应以当前 `u_max/c_max` 先过滤；应构建覆盖宽范围的候选池（参考 V5 `port_strategy.py:68-77`：`POOL_SCORE_MIN=50, POOL_U_MAX=0.40, POOL_C_MAX=0.45`，并可按预注册上限设更宽边界），记录 `u,C,b_bull,b_bear` 供标签和模型使用。
   - 标签必须对候选池统一生成（同一退出几何），使被旧 gate 拒绝的样本也可进入 ML 训练/验证；`gate_passed` 作为**特征/标签层之外的决策输出**或模型输入，不预切样本。
3. **两条合法更新路径（建议都实现为可版本化机制，不混用）**
   - **自动研究（确定性选参）**：每个 walk-forward fold 只在训练+验证的因果窗口内（带 purge+embargo、标签成熟度约束）评估预注册的 `(u_max, c_max)` 小网格；按净 EV/LCB + 最小笔数 + robustness plateau 选择（参考 V5 `port_strategy._select_base_gate` 的 30d validation 思路，但必须记录所有 trial 到 ledger，禁止 101 点无记录搜索/事后 cherry-pick；选择后在 OOS 冻结）。
   - **ML 学习**：模型输入包含 `u,C,b_bull,b_bear` 等，输出门控概率/期望净 R（或由模型预测最优每 fold 阈值），`u_max/c_max` 作为可学习/可搜索的决策参数写入模型 metadata 与 config snapshot。无论是 soft gate 还是 learnable threshold，其训练/选择都只能使用 train/val 因果窗口；test/holdout 只读一次；最终值必须出现在 `config.json`、`summary.json`、registry manifest 与实验 ledger 中。
   - 禁止 LLM/RDAgent 直接写参数到生产；RDAgent 只能生成 `ExperimentSpec`（见 PDF lines 2940–3050、4050–4140），由校验器检查 allowlist/数据时间边界/风险/Gate/Holdout 后才能进入训练队列；`u_max/c_max` 更新必须经 deterministic gate + 人工批准（PDF 的治理平面/Champion-Challenger 规则）。
4. **当前 `models/meta_label.py` 与新参数的关系**
   - 当前 `train_meta_label` (`models/meta_label.py:135-211`) 只训练 `win` 二分类并在 val 选概率阈值；它没有显式学习/选择 u_max、c_max。若需求是“u_max/c_max 由 ML 训练更新”，必须新增：要么在模型结构中输出/学习有效 gate 阈值，要么在每个 fold 做 u/c 网格+模型联合选择（训练 val 内），或者把 gate 变成 soft score 并将阈值作为可微/可校准参数；否则只是“研究脚本更新”，不是 ML 产出的参数。
   - 现有 V5 `port_strategy.py:462-523` 已把 `(u_max,c_max,min_score)` 作为 retrainable base gate 在验证窗选择，并把候选池故意放宽（`:68-77`）供 meta-label 学习拒绝样本；这是比当前 smc_e2e 更贴近新需求的参考结构，但仍需补：记录全部 trial、防默认回退 `(0.30,0.30,60)`、多随机种子/鲁棒性平台、在 true holdout 上只评估一次（见 §3）。
5. **标注失败/不可用时的 fail-closed**
   - u/c 网格无满足最小笔数的候选时，应输出 `INSUFFICIENT_EVIDENCE/ABSTAIN`，不得静默回退到某个默认 `(u_max,c_max)` 并产生交易（V5 `port_strategy.py:485-486` 目前会回退到 `(0.30,0.30,60.0)`，这是应避免的默认口令）。

---

## 2. 新需求 (2)：采用 V5 新退出语义的审计与改造清单

### 2.1 目标语义（用户给定 + V5 live 参考）

| 事件 | 新语义 | 费用/执行 |
|---|---|---|
| Entry | 15m close - dir×0.20×ATR14 限价，仅 `t+1..t+3` 可成交，绝不同 bar | maker 2.0 bps |
| TP1 | 1.5R，**LIMIT reduce-only 平 30%**（maker） | maker 2.0 bps（假设限价触价成交；需队列/未成交风险说明） |
| TP2 | 2.0R，**MARKET reduce-only 平剩余 70%**（taker），若 TP1 未触发而价格跳到 TP2，应先完成/考虑 TP1 与 TP2 的剩余量关系（见风险） | taker 5.5 bps + 不利滑点；gap 时市价实际成交价处理 |
| SL | 原始 `entry -/+ max(1.5×ATR14,0.5%×entry)`，**STOP_MARKET reduce-only 全量剩余** | taker 5.5 bps + 不利滑点，gap 按开盘价保守成交 |
| TP1 后管理 | **不移动保本**；SL 保持原始止损，直到 TP1 fallback 或 TP2 发生 | — |
| TP1 fallback (V5 policy A) | TP1 已成交后，若价格**严格越过 TP1**（long: high > TP1 / short: low < TP1）但未触及 TP2，则首次回落/回升到 TP1（long: low <= TP1 / short: high >= TP1）时，按 **TP1 价平掉剩余 70%**；V5 live 是 `reduce-only STOP_MARKET trigger=TP1` | taker 5.5 bps + 滑点；gap 穿越触发价应保守按开盘价；需取消未成交 TP1 限价剩余 |
| 超时 | 与 V5 live 对齐：无固定超时（或按明确预注册）；当前 `label_max_hold_bars=0` 保持一致 | — |
| 同 bar 冲突 | 保守模式：SL 与 TP/fallback 同 bar 时 SL 优先；TP1 与 TP2 同 bar 时：TP1 先 maker 30%，剩余 70% 以 **TP2 market taker** 平（不能沿用 V5 simulator 的 same-bar maker 行为）；TP1 与 SL 同 bar 保守 SL 先 | 需单测覆盖 long/short、gap、minQty |

### 2.2 当前 `smc_e2e` 需要改的具体位置

1. **`e2e/config.py` 与 `configs/e2e_bybit.yaml`**
   - `tp1_fraction` 0.50 → **0.30**；`breakeven_after_tp1: true` → **false/删除**；增加明确 `exit_policy: "A"`（或 `tp1_fallback_enabled: true`）、`tp1_fill_mode: "limit"`、`tp2_fill_mode: "market"`、`sl_fill_mode: "stop_market"`、`tp1_fallback_fill_mode: "stop_market"`（或 `exit_fill_model` 完整枚举），并在 `validate_config` 冻结这些新语义；删除旧 `frozen_geo` 中 `tp1_fraction=0.50, breakeven_after_tp1=True` 硬校验（`config.py:299-318`）。
   - `configs/e2e_bybit.yaml` 的 `costs.taker_fee_rate` 注释“market exits (SL / TP1 / TP2)”需改：TP1 是 limit/maker；TP2/SL/fallback 是 taker。`taker_slippage_bps` 当前 0.0；PDF 要求成本压力敏感性 0/2/5 bps，作为独立运行而非静默值。
   - `max_concurrent_positions` 保持 3（3 标的约束；V5 `port_strategy.py:8` 注释写 max 4 是旧文档漂移，不采用）。
2. **`labels/triple_barrier.py`**
   - `leg()` (`:153-171`) 当前无论 `is_maker` 都收 `taker` 手续费（`:167 f = fill_px * q * taker`）——**bug**，必须先改为 maker 使用 `maker` 费率、taker 使用 `taker` 费率；否则 TP1 LIMIT maker 会被错收 5.5 bps。
   - `:217-226` TP1 当前 `is_maker=False` → 改为 `is_maker=True`，`tp1_fraction=0.30`；同 bar TP2 (`:223-225`) 改为剩余 70% 以 **taker** 成交（与 V5 simulator/labels 的 same-bar maker 行为区分）。
   - `:177` `be_stop = entry if breakeven_after_tp1 else sl` 与 `:231-251` post-TP1 SL→entry/STOP_BREAKEVEN 逻辑全部移除：保持原 `sl`；新增状态 `armed`（TP1 成交后严格越过 TP1 才置 true）和 `fallback` 分支：`armed and price crosses back to tp1` 时平剩余 `1 - tp1_fraction`（市价/stop-market，含滑点与 gap 保守处理），退出原因新增 `TP1_FALLBACK` / `TP1_TP2_MARKET` 等，保留 `STOP_LOSS`；不得用 `TP1_STOP_BREAKEVEN`。
   - 与 `risk.engine.split_exit_qty` 的步长/minQty 拆分保持一致：当前 labels 固定 30%/70% 分数（`:143-145`），但实际 Bybit 数量经 `split_exit_qty` (`risk/engine.py:65-86`) 会 floor 到 step；极小仓位时 `split_exit_qty` 返回 `(q,0)`（`:72-73`）导致标签/回测 30/70 与实盘不一致。需定义并测试：小仓位不允许 30/70 分解时，是全部按 TP1 还是跳过/调整，三处（labels/simulator/live）一致。
   - 当前 `:254 apply_funding` 放在退出分支 `break` 之后，退出 bar 的 funding 丢失；且 `:269-273` 只核对事件数量不校验 rate/interval/值。按 PDF funding 校准：使用**真实结算事件序列**、per-symbol interval（不得硬编码 `funding_interval_hours=8`；虽然当前 lake 全为 8h，代码不能假设）、把每笔结算事件计入账户账本；缺失/不完整事件应使样本无效/fail-closed（`funding_complete=False` 不能进入训练），并明确窗口 `(entry_close_ms, exit_close_ms]` 或 `[entry, exit)` 与 simulator/实盘一致。
   - `max_hold` (`:100,203-206,255-258`) 与 V5 live 无超时对齐时保持 0；注意 V5 `port_strategy.py:52 HOLD_BARS=96` 与 V5 live/当前 label 默认不一致，不能混用；若未来设 >0，labels/simulator/live 必须同步。
3. **`backtest/simulator.py`**
   - `:367-383` TP1 当前 `maker=False` → maker=True；`:372-373` 删除 `pos.sl = pos.entry_px` 保本；`:395-419` 移除 STOP_BREAKEVEN、保持原 `pos.sl`；新增 Position 状态（`fallback_armed`, `tp1_fill_ts`, `fallback_trigger` 等，`Position` dataclass `:122-150` 目前无这些字段），在 post-TP1 检测：若 TP1 后 bar 的 high>tp1/long 或 low<tp1/short（且未到 TP2），置 armed；后续 bar 若 low<=tp1/long 或 high>=tp1/short，按 TP1 市价/stop-market 平剩余（`TP1_FALLBACK`）。V5 simulator `:363-365,411-412,427-431` 是结构参考，但需修 V5 的 gap 处理（见 §3）。
   - `close_leg` (`:215-251`) 已支持 `gap_open` 对 taker 的条件，但 TP2 market/新 fallback 必须传 `gap_open=o`（当前 TP2 market 分支未传 gap；fallback 尚无实现）；按新语义明确 TP1 maker 触价成交队列假设与 TP2 market quote-trigger 成交假设；V5 simulator `:420-421,428` 也未传 gap，需在 smc_e2e 修正，不能照搬。
   - 同 bar 优先级与 TP1/TP2 同 bar：当前保守 pre_tp1 `:358-366` SL 优先；TP1 后 `:378-382` TP2 平剩余（taker）可保留；新 fallback 冲突时明确 SL 优先/TP2 优先顺序，并加测试。
   - 费用与 round 记录：`rounds` 增加每腿 maker/taker 标记、exit policy、fallback 原因、funding events；`pipeline/_rounds_to_df` 与报告 attribution 更新；`run_meta.exit_fill_model` 不应再写泛化 `"market"`（`pipeline/e2e.py:539`），应写新混合模式。
4. **`risk/engine.py`**
   - `split_exit_qty` (`:65-86`) 需按 30/70 重新核对；小仓位语义与 labels/simulator/execution 统一；`_BYBIT_SPECS` 保持 Bybit 精度；`calc_order_qty` (`:89-118`) 数量/风险/保证金/杠杆保持冻结；PDF 强调风险层独立，模型不能改风险/杠杆/并发/费用。
5. **`execution/bybit.py`**
   - 当前只有 `entry_limit`、`exit_market`、`tp1_market`、`tp2_market`、`stop_loss_market`（`:311-334`）；新语义需要新增 **TP1 LIMIT reduce-only**（30%）与 **TP1 fallback STOP_MARKET reduce-only trigger=TP1**，并实现 Bybit 无原生 OCO 的订单状态机（entry partial fill → SL/TP1 数量同步，TP1 partial fill/TP2/fallback/SL 并集与撤销/对账；PDF lines 2626–2720、4070–4130 明确指出）。当前 `execution/bybit.py` 的 `DemoExecutionAdapter` 仅下单封装，距实盘状态机/对账还不够；按 PDF 应迁移到 NautilusTrader 官方 Bybit Adapter/Testkit，不在 `smc_e2e` 另造执行引擎。
6. **`pipeline/e2e.py` / 报告 / 文档 / 测试**
   - 生成 labels/candidates 时若 gate 解耦，候选数、folds、B0/B1 指标全部变化；旧实测表（`docs/E2E_ARCHITECTURE.md:146-149`、`docs/E2E_BYBIT_RUNBOOK.md:94-130`）在新退出/非冻结 u/c 后**全部失效**，必须重新跑并替换，不可保留旧数字作比较（除非另名 legacy v4）。
   - `pipeline/e2e.py:263-269` 报告文字（“exits are market/taker”、`baseline_id`）、`summary` 的 `baseline_id`（`:538,580`）需改成新退出描述 + u/c 当前值/选择 provenance；保留旧 v4 基线需明确标为 legacy。
   - 测试：`tests/test_labels_simulator.py:34-78,103-131,190-227` 全部按 50%/breakeven/TP1_TP2 旧语义写；需新增/重写：TP1 maker 30% 手续费、TP2 market 70%、TP1 fallback（armed/未 armed/回落/止损原 SL/不保本）、same-bar TP1+TP2（TP2 taker）、gap 成交、minQty 拆分、short 对称、funding 事件账本/缺失 fail-closed、timeout 0；`tests/test_config.py` 改为允许 u/c 范围与 provenance、拒绝冻结字段漂移；`tests/test_features.py:39-40` gate 过滤测试随候选池解耦调整；`tests/test_pipeline.py:43` baseline 更新。
7. **`E2E_CONTRACT.md` / `E2E_ARCHITECTURE.md` / runbook**
   - `.herd-e2e/E2E_CONTRACT.md:82,85,151-152,164-172` 需整体重写退出语义、费用模式、u/c 非冻结契约、funding 窗口、失败/超时；`docs/E2E_ARCHITECTURE.md:80-93,116-119` 与 runbook `:40-42,137` 同步；否则实现与契约再次分叉。

---

## 3. V5 `automation/deterministic-research-loop` 参考实现审计（不能盲抄的部分）

### 3.1 可直接借鉴的正向部分

- `bybit_lab/smc/params.py:13-45` 已把 SMC v5 几何/风控与 `u_max,c_max,min_score`（retrainable gate params）分开；`:82-96` 给 `GRID_U_MAX/GRID_C_MAX/GRID_MIN_SCORE`。这与新需求 (1) 方向一致。
- `live/bybit_smc_v5_live.py`：
  - `params_json` 只允许覆盖 `u_max,c_max,max_belief_min,min_score`（`:308-318`），且强制 `tp2_fill_mode="market"`、`exit_policy="A"`；几何/风控来自 `baseline_params` 冻结。
  - TP1 = LIMIT reduce-only（`:943-971`）；TP2 = MARKET reduce-only（`:269-281, 842-870`）；SL = STOP_MARKET reduce-only（`:912-941`）；TP1 fallback = STOP_MARKET reduce-only trigger=TP1，在 TP1 filled 且价格严格越过 TP1 后挂出并取消未成交 TP1 限价剩余（`:823-838, 872-910`）；TP1 后不移动 SL 到 entry，仅用 `_sync_sl_qty` 调整剩余数量（`:1195-1212`）。
  - `autoresearch/0.constitution.md:8-18,44-80` 明确 allowlist 边界、Holdout 不可调、Gate 独立、预算/试验计数；`autoresearch/port_strategy.py:68-77` 用宽候选池（pool 比 gate 宽）避免只训练通过 gate 的样本——这些都和 pdf 校准一致。
- `ml/scaling.py` 做 model/data/compute/market 四轴×3 seeds，记录真实 validation 指标（`RECORD_FIELDS:60-67`），只对 loss 拟合幂律，不假设 EV/Sharpe 幂律，HOLDOUT 不触碰（`:11-14, 222, 399`）——符合 PDF §Scaling 要求，可作为后续 `smc_e2e` scaling 设计参考。

### 3.2 V5 参考中必须避开/修复的缺陷（PDF 自己已点名部分）

1. **训练失败自动回退成原生 SMC（fail-open）**：`/tmp/smc_v5_auto/ml/evaluate.py:449-463` 捕获 `fit_fn` 异常后 `fit_result=None`，`_resolve_signal_fn` (`:374-383`) 返回 `None` → `SMCBacktester` 使用原生 SMC gate，并标 `native_gate_fallback=True`；这会把训练失败混进基线统计，PDF lines 2429–2490 明确要求改为 `TRAIN_FAILED/INVALID`。`smc_e2e` 目前 `pipeline/e2e.py:436-440` 在 val 不足时 abstain 是对的，但需同样覆盖训练异常/空样本（不应回退 B0 冒充 B1）。
2. **Gate funding fail-open**：`/tmp/smc_v5_auto/ml/gates.py:133-138` 当 `funding_coverage is None` 默认 `status="OK"`；PDF 明确要求缺覆盖证明必须拒绝（fail-closed）；另外 `ml/labels.py` 虽产出 `funding_complete`（`:229-250, 348`），但 `ml/dataset.py:81` 的 `matured` 只用 `labels.valid`、grep 显示无 `funding_complete` 过滤——与 PDF lines 2480–2490 的批评一致。`smc_e2e` 应保证 funding 不完备样本不进入训练/评估，且 Gate 缺失即拒。
3. **V5 simulator/labels/port_strategy 与新退出语义不一致**：
   - `bybit_lab/smc/simulator.py:343-345` TP1 maker=True 正确；但 `:358-362` 同 bar TP1+TP2 时 TP2 仍用 `maker=True`，忽略 `p.tp2_fill_mode=="market"`；`ml/labels.py:182-184` 同样 `not tp2_market` 对 same-bar TP2 用 maker；`port_strategy.py:353-356` 同 bar TP2 也是 maker；而用户要求 TP2 始终市价 taker（70%）。`smc_e2e` 必须统一为 TP1 maker 30% + TP2 market taker 70%（even same bar）。
   - `simulator.py:420-423` post-TP1 的 TP2 market 调 `close_leg` 未传 `gap_open=o`；`:427-430` TP1 fallback 也未传 `gap_open=o`；`ml/labels.py:198-205` fallback/TP2 market 无 gap_open 处理；`port_strategy.py:353-380` 也无 gap。stop-market/market 在跳空穿越时按触发价成交会偏乐观，需在 `smc_e2e` 补 gap 保守成交或明确披露/敏感性。
   - `port_strategy.py:52 HOLD_BARS=96`（以及 `:20-22` 的 96-bar timeout 描述）与 V5 live/当前 `smc_e2e` 的 no-timeout 默认不同；V5 `port_strategy.py:32-33` 还声明 labels 不含 funding（“lake ends 2026-11-01”），与 live/PDF 真实 funding 账本不一致；`port_strategy.py:8` 写 max 4 concurrent 与 `params.py:29` 的 3、以及 SMC_v4 的 3 不一致。不要把 96-bar timeout/4 concurrent/labels-no-funding 带入新 smc_e2e。
   - V5 simulator `finalize` (`:302-309`) 对强制边界平仓也计入连亏/冷却（与旧 smc_e2e 曾修复的问题同类），且 `_finalize_round` 等 live 代码需状态机测试；`smc_e2e` 已按 `update_streak=not boundary_close` 修正（当前 `simulator.py:307`），要保持。
4. **V5 live 订单竞态/部分成交**：
   - `_monitor_position` 在 TP1 未成交时也先检查 TP2（`live/bybit_smc_v5_live.py:805-821`），`tp2_close_qty` 只取 `qty_tp2`（`live/smc_core.py:228-234`）；若 quote 跳变先触发 TP2 市价而 TP1 限价尚未成交/被拒，可能只平 70% 并把 30% 留在 TP1/SL 风险中。新语义要求“TP1 后 TP2 平剩余”，应在状态机中保证 TP1→TP2 数量/事件顺序，或明确 TP2 触发时按 `qty_remaining` 处理并测试。
   - Bybit 无原生 OCO，TP1 partial fill、TP1 fallback STOP_MARKET 与 TP2/SL 同 bar/同日竞争、fallback 触发价已被穿越的下单合法性、部分成交/撤单竞争、断线重启恢复都要在 Nautilus Testkit/1m/TradeTick 仿真里验证；PDF lines 2626–2720, 3700–3750 已强调不能用 15m OHLC 还原真实路径。
5. **V5 `_select_base_gate` 的无解回退**：`port_strategy.py:485-486` 所有网格点验证笔数不足时静默 `(0.30,0.30,60.0)`；应 fail-closed/ABSTAIN（或预注册 fallback 并记录原因与 trial count），否则“无证据时的默认参数”无法审计。

---

## 4. PDF 主线校准对当前架构的审计意见

| PDF 校准点（`/tmp/e2e_scaling_law.txt`） | 当前 `smc_e2e` / 现状 | 审计意见 / 建议 |
|---|---|---|
| 研究/执行/算力/治理分离（lines 2530–2585, 3890–4140） | `smc_e2e` 单进程内完成 data→features→labels→train→backtest→gates→registry；无 ExperimentSpec/独立执行队列；无 Kaggle/算力平面；`pipeline` 自己算 gate 并写 registry（虽 `registry` 不自动 activate） | 保留 deterministic loop，但拆出清晰平面接口：`ExperimentSpec`（hypothesis/data/config/feature/label/protocol/model/budget）→ 校验器（allowlist、symbols=3、timeframe=15m/data boundary/预算）→ 训练（本地/Kaggle）→ 回测/评估 → 独立 Gatekeeper → Registry（人工批准）。当前先修 u/c+exit，别把 RDAgent 接进交易进程 |
| LLM 不进入日常交易执行；RDAgent 只提 ExperimentSpec，不能改 Gate/风控/Holdout（lines 2940–3050, 4050–4140） | `smc_e2e` 已是无 LLM 的确定性循环（好）；但 `u_max/c_max` 更新、gate 参数与阈值没有“受保护/allowlist”代码边界 | 在 config 层定义 `FROZEN_*` vs `RESEARCH_KNOBS`（u_max,c_max/模型）；Gate/risk/Holdout/费用/风控以只读受保护模块或 schema hash 管理；RDAgent 未来只写 ExperimentSpec，不直接改源码/参数；所有实验 trial 入 ledger 计 N |
| NautilusTrader 作为最终回测/交易语义权威（lines 3528–3780, 4070–4290） | `smc_e2e` 用自建 15m bar simulator；本机 `conda rdagent`（Python 3.10）无 nautilus_trader/polars，PDF 建议 Nautilus 2.0.0rc11 需独立 Python 3.13–3.15 环境；`execution/bybit.py` 自建 REST 客户端/订单封装 | 当前自建 simulator 只能作为研究快速回测/诊断，不能宣称最终验收语义权威；建立独立 `nautilus-v2` 环境（2.0.0rc11）+ 官方 Bybit Adapter + BacktestNode/Testkit：先做固定 fixture 的 parity test（entry/TP1 limit/TP2 market/SL/fallback/funding/partial fill），再迁移最终验收；不要继续扩写自建 Bybit REST/WS 执行器；V5 live 的 1.221 monkey patch 不整体复制 |
| 1m/TradeTick 成交仿真与真实 funding settlement（lines 2690–2790, 3710–3750, 4180–4260） | 当前只有 15m OHLCV + 8h funding 聚合；labels/simulator 用 OHLC 推断 TP/SL/fallback 顺序；`funding_interval_hours=8` 固定、按数量核验、simulator funding 在 `(prev,cur]` 循环而 labels 在 `(entry,exit)`/退出 bar 处理不一致 | 明确披露 15m OHLC 局限（不能知道同 bar SL/TP/fallback 先后；TP1 limit 队列未建模）；补充 1m/TradeTick/QuoteTick 数据与成交仿真；funding 改为真实结算事件账户账本（每次 settlement 按真实 `ts_event/rate/interval` 更新持仓/余额；Nautilus v2 原生 FundingSettlement 不得与 labels 重复扣费），per-symbol interval、缺失 fail-closed；当前先保证 labels/simulator/future live 三条路径用同一退出/资金费引擎 |
| fail-closed（lines 2429–2490, 3500–3530, 4920–4955） | `smc_e2e` 已修：`insufficient_val` abstain（`pipeline:436`）、purge+embargo、funding_note（`pipeline:406-410`）、gate 收紧；但仍存在 funding count/8h 假设、`panel` 中 NaN→0（`panel.py` 329-331ish）、`models/_matrix` NaN→0、V5 参考的 train-fallback/gate funding fail-open | 统一 fail-closed：训练异常/空样本→`INVALID` 不回退 B0；funding 缺失/不完整→样本无效且 gate 必失败；gate 缺字段→失败；禁止静默默认参数/fill；所有输出记录 `status=REJECT/ABSTAIN/UNVERIFIABLE` 和原因 |
| Trace/Replay/证据链（lines 4333–4998） | `smc_e2e` 有 `config_hash`、`data_audit.json`（含 sha256 `data/bybit.py:266,302`）、`panel_manifest`、registry manifest、`ledger.jsonl` 仅摘要；无统一 cycle/experiment/task/run/artifact/decision ID、无结构化事件表、无 Trace Span、无 Audit Replay vs Re-execution、无独立重算 Gatekeeper | 按 PDF M0 先做证据链：统一 ID + append-only events（SQLite/JSONL）+ 数据/代码/配置/模型/回测/执行 manifest 哈希 + 每笔 order/fill/funding event ledger + 独立 Gatekeeper 从 raw trades 重算指标/causality audit；Trace 不完整/哈希不匹配标 `UNVERIFIABLE`，不得晋级；Dashboard 只读证据浏览；不必先上 Langfuse/Prometheus |
| Scalability Law 须实证（lines 3330–3400） | `smc_e2e` 尚无 scaling 模块；V5 `ml/scaling.py` 已有四轴×3 seeds、只对 loss 拟合幂律且不触碰 holdout（可借鉴）；V5 `ml/scaling.py` trial 记录/ledger 集成需确认所有 cell 入账；当前 `smc_e2e` 单一 LightGBM meta-label，无第二模型族/TCN | 在 u/c/exit 修复后增加 scaling 实验：数据窗/模型大小/context/算力/资产轴（仅 BTC、BTC+ETH、BTC+ETH+BNB，无 SOL/无关资产），≥3 seeds；报告**真实** OOS net EV/PF/maxDD/Sharpe/turnover/cost 曲线 + 训练 loss；不假设 Sharpe/EV 幂律；同一验证集选出的最优模型不得再宣称 OOS；锁定候选后才做 holdout 一次评估 |
| 受保护 Gate/Holdout、Champion/Challenger、人工批准（lines 2940–3050, 3370–3400, 4140–4290） | `smc_e2e` 无独立锁定 holdout（`docs/E2E_ARCHITECTURE.md:165-166` 自承）；最后 fold partial；每天可重训但没有 champion/challenger 状态机；gate 逻辑在 pipeline 内部 | 增加 sealed holdout/预注册候选（当前 13-fold rolling 可保留为 prequential，但要另设 sealed 12m holdout，按 V5 constitution `:44-59` 只评一次）；Champion/Challenger 独立 registry，需人工批准；Gate schema hash 入 registry；旧实测结果在变更后全部作废并重跑 |

---

## 5. 执行顺序与验收点（建议）

1. **先改契约与配置**：更新 `.herd-e2e/E2E_CONTRACT.md`、`docs/E2E_ARCHITECTURE.md`、`configs/e2e_bybit.yaml`：
   - 新退出语义默认：`tp1_fraction=0.30`, `breakeven_after_tp1=false`(或删除), `exit_policy="A"`, `tp1_fill_mode=limit_maker`, `tp2_fill_mode=market_taker`, `sl_fill_mode=stop_market_taker`, `tp1_fallback_enabled=true`, `tp1_fallback_mode=stop_market_trigger_tp1`；`max_pending_bars=3`, `max_concurrent_positions=3` 等冻结几何/风控不变。
   - `u_max/c_max` 作为 `research_knobs`/artifact 参数，给出种子默认但 `validate_config` 只检查边界/类型，不再按 `baseline_id` 硬校验；保留冻结几何/风控/执行字段断言（更新后的 v5 退出几何）。
2. **改特征候选层**：`features/smc.py` 输出 `gate_passed` 仍可作特征；新增 `build_candidate_pool`（宽 `pool_u/pool_c` 或不过滤 u/C，仅 ready + min_score/score 方向），把 `gate` 决策留给 per-fold 选参/模型；`panel.build_candidate_matrix` 保留 `u,C,b_bull,b_bear,gate_passed` 特征；同步 `tests/test_features.py`。
3. **改标签/模拟器/风控/执行**：
   - `labels/triple_barrier.py`：修 `leg()` maker/taker 费率 bug；TP1 maker 30%；TP2 taker 70%（含 same bar）；删 BE；加 armed + TP1 fallback（原 SL 保持、gap_open、taker）；对齐 `split_exit_qty`；修 funding 窗口/真实事件/per-symbol interval；`max_hold=0` 一致。
   - `backtest/simulator.py`：同一状态机实现；`Position` 加 fallback 字段；TP1 maker=True；TP2/fallback/SL market 带 gap；边界破平仓不计连亏保持；round/legs 字段与 reports。
   - `risk/engine.py`：`split_exit_qty` 小仓边界、风险/并发/杠杆不动；`execution/bybit.py` 或后续 Nautilus adapter 增加 TP1 limit/fallback stop-market 语义（但最终执行以 NautilusTrader 权威为准）。
4. **改 pipeline/报告/测试并重跑**：
   - `pipeline/e2e.py`：旧报告/`exit_fill_model`/`baseline_id` 更新；u/c 选择/模型参数 provenance 写入 `config.json`/`summary.json`/registry/ledger；旧 `runs` 实测数字全部标 legacy 或删除，不引用为当前结论。
   - 测试覆盖全部新语义与边界（long/short、TP1 only、TP1+TP2 same bar、TP1 fallback、armed/unarmed、原 SL、gap、minQty、funding 缺失、training failure abstain、u/c allowlist/冻结字段拒绝、future-mutation 因果）。
5. **PDF 后续路线（不要混进本次小改动）**：
   - M0 证据链（统一 ID/events/Manifest/独立 Gatekeeper/Replay）→ M1 NautilusTrader v2.0.0rc11 独立环境 + Bybit Adapter + BacktestNode/Testkit parity → M2 1m/TradeTick 成交仿真 + 真实 funding settlement 账本 → M3 Scaling Law 四轴×3 seeds（loss 幂律拟合只作诊断，报告真实 net EV/Sharpe）→ RDAgent 仅 ExperimentSpec（allowlist/Gate/风险/Holdout 不可改）。

---

### 只读验证记录

- 读取 `/tmp/e2e_scaling_law.txt` 关键段（2000–2260、2380–2800、2940–3080、3300–3430、3490–3780、4330–4998）。
- 读取 `/tmp/smc_v5_auto` 当前 HEAD `299e13d`（branch `automation/deterministic-research-loop`）及上述文件与具体行。
- 读取/检索当前 `SMC_v4/smc_e2e`、`configs/e2e_bybit.yaml`、`tests/`、`docs/E2E_ARCHITECTURE.md`、`.herd-e2e/E2E_CONTRACT.md`；确认当前 config 仍硬校验 `u_max/c_max` 与旧 `tp1_fraction=0.50/breakeven=true`，labels/simulator 仍为旧退出/全 taker/保本逻辑，tests 仍断言旧语义；确认 V5 参考中的 TP2 same-bar maker、fallback/TP2 gap 缺失、`ml/evaluate.py` 训练失败回退、`ml/gates.py` funding None 默认 OK、`ml/dataset.py` 未过滤 `funding_complete` 等问题。未修改代码/仓库文件。
