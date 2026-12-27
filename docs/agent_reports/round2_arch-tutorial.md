# Round 2 — 交叉复核（arch-tutorial）

- 复核对象：`02_conversation_audit.md`、`03_bybit_data_scout.md`、`.herd-e2e/E2E_CONTRACT.md`、`SMC_v4/configs/e2e_bybit.yaml`、`SMC_v4/smc_e2e/config.py`，以及当前已落地的 `smc_e2e/` 实现快照（data/features/labels/backtest/evaluation/risk/models/pipeline/cli/execution）。
- 只读复核；未修改其他文件。已运行只读校验：`config_hash`/env override、特征矩阵计数、`generate_folds` 边界、`embargo`/`warmup` 引用位置；未跑训练/回测。

---

## 1. 与我上一轮建议不一致的关键决策与最终立场

| 决策 | 当前契约/配置/实现 | 我的最终立场 | 证据 |
|---|---|---|---|
| **u_max / c_max 基线** | 契约 `E2E_CONTRACT.md:82`、`config.py:92-93`、`e2e_bybit.yaml:59-60` 固定为 **0.30 / 0.30**（注释称 `v4.1.0 frozen`） | **不支持单一默认静默选 0.30/0.30；必须加 `baseline_id` 并双基线预注册对照**：一是 `v4_log_run` = **0.35/0.40**（任务 brief 明确写的冻结几何，且 `configs/params_log_run.yaml:24-25`、`backtest/smc_core.py:121`、`backtest/smc_backtest.py:504-505` 一致）；二是 `v4_1_frozen` = **0.30/0.30**（`strategy/frozen_params.py:38-40`、`configs/frozen_params.json:19-20`）。若只能有一个 headline，按用户 brief 的 0.35/0.40；0.30/0.30 只能作为对照臂，因为它是 138 笔 IS / 35 笔 OOS 事后过滤样本上选的，`docs/LESSONS_TP_FITTING.md:62-68` 自己承认不是重跑回测、样本太小不能当盈利证明。 | `SMC_v4/README.md:36,57` 同时记录了旧值 0.35/0.40 与当前 0.30/0.30；`03_bybit_data_scout.md` §4/§10 也把该歧义列为必须显式版本化的问题。我上一轮说“默认 0.35/0.40”与数据 scout 推荐 (a) 0.30/0.30 的分歧，结论是**两臂都跑+报告**，不 cherry-pick |
| **退出/费用模型** | 契约 `E2E_CONTRACT.md:84,151` + `e2e_bybit.yaml:31-35`：入场限价 maker 2.0 bps，**SL/TP1/TP2 全部 market/taker 5.5 bps**；TP1 1.5R 平 50% + SL→保本，TP2 2.0R 平剩余；无 TP1 fallback | **同意当前契约，收回我上一轮树注释里“TP1/TP2 limit maker”的写法**。v4 实盘/OKX 复现都是市价 `reduce_only` 平仓（`SMC_v4/README.md:32`；`backtest/smc_backtest.py:381-384` 用 market 单），所以 v4 几何下全 taker 退出是对的；但要求在 config/contract 增加显式 `exit_fill_model: market` 字段并写 parity 测试，禁止混用 v5 的 30/70 + limit TP1/TP2（`SMC_v5_for_BYBIT/bybit_lab/smc/params.py:27-49`）或 `LESSONS` 的历史 50%+BE 写法；0/2/5 bps 滑点敏感性作为独立运行记录 | `03_bybit_data_scout.md` §4 用 demo CSV 复核 Bybit maker 2.0/taker 5.5；`02_conversation_audit.md:124,126` 指出 v5 30/70 与 v4 文档混用、市场 TP2 费率转换只覆盖 33.37% 的旧坑，当前 v4 全 taker 规避了该坑 |
| **max_concurrent_positions** | 契约 `:86`、`config.py:159`、YAML `:104` = **3**（注释 `3 symbols (was 4)`） | **同意 3**（3 标的、任务 brief 明确 3 个），但这是对 `frozen_params.py` 中 4 的显式版本偏离，必须写入 `baseline_id`/manifest 并加 `validate()`；不要复制 `SMC-E2E/configs/strategy.yaml:30` 的 3 同时又引用 v4.1 frozen 文件作为“未改”的证据 | `configs/frozen_params.json:23` 为 4；`03_bybit_data_scout.md` §4/§6 指出 brief 的 3 只出现在 `SMC-E2E/configs/strategy.yaml:30`；当前配置注释已说明，但仍缺 `baseline_id` |
| **Walk-forward 协议** | 契约 `:89-91`、`config.py:111-123`、YAML `:68-80`：`start 2022-01-01`, `end 2026-12-24`, `train 18m / val 3m / test 3m / step 3m`，purge=4、embargo=4，`label_max_hold_bars=0`（持有到 SL/TP），无锁定 holdout；实测 `generate_folds` 产出 **13 folds**，首 OOS 2023-10，末 fold 2026-10..12 | **接受 18/3/3 rolling 作为主协议（比旧 `wu_e2e` 1 个月 H1 训练更稳、降低 60 特征/5.7k 样本的过拟合），但必须：(a) 修 fold 边界实际 purge+embargo 间隔（当前无间隔）；(b) 锁定最终 holdout（建议 2026-01..2026-12）并只评测一次，或至少强制 pre-register+月聚类 bootstrap；(c) 增加按月重训对照臂，才能与既有 58-month NO-GO 基线（`bybit_lab/README.md:11-21`）比较；(d) 因 `label_max_hold_bars=0`，验证/测试集要按 `outcome_close_ms` 截断，不能仅按候选 `ts` 分窗（否则长持有 label 跨窗）。** | `02_conversation_audit.md:121-126,129-132` 明确要求内层 purged train/val、锁定 holdout、月聚类、三重障碍 net-R、费用/funding 与边界核算；`03_bybit_data_scout.md` §6 也强调 purge/embargo 与最小交易数 |
| **模型设计** | 契约 `:92-95` + `models/meta_label.py`：单个 LightGBM 二分类 `win = net_r>0`，每 fold 在 train 上训练、在 val 上从 `threshold_grid` 选阈值，test 仅用 `proba >= threshold` 门控；无 torch/B2/模型族对比/试验 ledger | **v1 单一 LightGBM 可接受为“可测量仪器”，但不能称之为 model evolution**：至少补 (i) 以 `net_r` 幅度为目标的回归/加权分类对照（`win` 二分类会忽视盈亏比几何）；(ii) 样本唯一性/并发权重（`labels` 已有重叠区间，未用于训练）；(iii) 概率校准/Brier + OOS 分月校准；(iv) 记录所有阈值/超参试验（ledger 计 N）；若任务要求 evolve，补第二模型族（如 logistic/另一组 LightGBM 超参或 torch 小模型）并在 val 上选，绝不在 test 选 | `02_conversation_audit.md:71,76,123`：wu_e2e 60 特征/5,744 行、73.05% IS 是训练集内表现、OOS≈40.5%；`LESSONS_TP_FITTING.md:17-21,46-54` 要求主指标为扣费期望而非胜率 |
| **Gate 阈值** | 契约 `:96-98`、`config.py:171-178`、YAML `:112-118`：`min_oos_trades=100, min_net_expectancy=0.0, min_profit_factor=1.05, max_drawdown_pct=0.25, min_bootstrap_lcb=0.0, min_positive_fold_ratio=0.5, require_positive_net=True` | **方向正确（net EV 为主），但阈值偏松且缺项**：对齐 `SMC-E2E/ml/gates.py:71-162` 的 L1 契约，至少 `PF > 1.2`、`maxDD ≤ 20%`、`month-cluster bootstrap LCB > 0`、`funding_costs_valid`、`Sharpe > 0`、`all stage OOS EV > 0`；并且 gate 结果必须在看 OOS 前预注册，不可看到结果后放宽 | `02_conversation_audit.md:129` 明确“Acceptance on net EV lower confidence bound > 0 with month-clustered bootstrap, Sharpe/Calmar/PF/maxDD and trade count; win rate only secondary”；当前 `min_bootstrap_lcb=0.0` 且在 `metrics.py:195` 用 `>=`，缺失值也可过 |
| **数据/命名** | 配置使用正确 Linux Bybit 根路径 + BTC/ETH/BNB；`data/bybit.py` 支持 `BTCUSDT`/`BTCUSDT-LINEAR.BYBIT`/`BTCUSDT.LINEAR`；无 SOL/OKX | **同意**；不要用 `SMC-E2E` 旧默认 `/home/da/桌面/database/.../futures_um`（那是 Binance UM）或 `bybit_lab` 旧默认 `/home/da/桌面/iflow/...`；但需补数据内容 hash 与 HTF 新鲜度校验 | `03_bybit_data_scout.md` §1-§4/§10；我在本机验证 3 标的 15m 各 175,493 根、funding 5,490 行、0 缺口；但 1h/4h 止于 2026-12-22，15m 止于 2026-12-23 20:45，30m 止于 12-21 |

---

## 2. 契约/配置/实现中必须修正的错误与风险（具体到字段/函数）

### P0（会直接影响正确性/泄漏/门禁有效性）

1. **`baseline_id` 缺失，且“v4.1 frozen”注释与实际字段不一致**
   - `configs/e2e_bybit.yaml:4-5,59-60,104` 与 `smc_e2e/config.py:72-97,159` 把 `0.30/0.30 + max_concurrent=3` 标为 `v4.1.0 frozen`；但 `SMC_v4/configs/frozen_params.json:19-20,23` 是 `0.30/0.30 + max_concurrent=4`，任务 brief 与 `params_log_run.yaml:24-25` 是 `0.35/0.40`。
   - **修正**：`E2EConfig`/YAML 增加 `baseline_id`（`v4_log_run` / `v4_1_frozen`）并让 `config_hash` 覆盖它；在 `config.py` 增加 `validate()`，对 `baseline_id` 绑定几何常量；manifest/report 写 `baseline_id`。

2. **`generate_folds` 没有 purge/embargo 间隔，`embargo_bars` 完全未使用**
   - `smc_e2e/evaluation/walkforward.py:40-81`：`val_start_ms == train_end_ms`、`test_start_ms == val_end_ms`（本机实测首 fold `val_start==train_end True`、`test_start==val_end True`）；`embargo_bars` 只在 `config.py:119` 与 YAML `:76` 定义，grep 无任何实现引用；contract `:89-91` 写 `purge_bars=4, embargo_bars=4`。
   - **修正**：fold 生成时在 train→val、val→test 边界各留 `purge_bars + embargo_bars`（或至少在 `matured_mask`/训练/验证 cutoff 里叠加两者）；把 `embargo_bars` 纳入 `generate_folds`/`matured_mask` 参数并在测试中断言边界差 ≥ `(purge+embargo)*BAR_MS`。

3. **`matured_mask(..., require_valid=False)` 默认 fail-open**
   - `walkforward.py:84-110` 默认 `require_valid=False`，只检查 `outcome_close_ms`；`labels/triple_barrier.py:258-295` 对 `NO_FILL`/`OPEN_AT_END` 给 `outcome_close_ms` 赋值但 `valid=False`、`filled=False`。
   - 当前 `pipeline/e2e.py:387-396` 通过显式 `filled_arr & valid_arr` 补上了，但 contract `:185-186` 只写 `outcome_close_ms <= ...`，直接调用 `matured_mask` 的其他代码会把未成交/未到期样本当 matured（甚至 `win=False` 污染训练）。
   - **修正**：`matured_mask` 默认 `require_valid=True`（或直接要求 `filled & valid & finite outcome`），contract 同步更新并加单测。

4. **`labels/triple_barrier.py` 与契约/模拟器不一致**
   - **签名不一致**：contract `:148` 写 `simulate_trade(bars, bar_idx, direction, cfg, funding=None)`，实现 `:298-305` 是 `simulate_trade(bars, symbol, bar_idx, direction, cfg, funding=None)`；调用方按 contract 写会 TypeError。统一签名。
   - **退出 bar 的 funding 丢计**：`labels/triple_barrier.py:207-256` 在命中 SL/TP1/TP2 时 `break`，`apply_funding(ts, c)` 在 `:252`，因此 `(entry_close_ms, exit_close_ms]` 的 exit-bar funding 不计；docstring `:11-12` 与 contract `:153` 声称计入。应把 funding 放在每 bar 退出判断前/或退出时先计入再 break，并与 simulator 统一窗口。
   - **标签/回测入场与 funding 时间窗不一致**：labels 用 `entry_ms = close_ms[entry_idx]`（`labels:137`），仅在 `fts > entry_ms` 计 funding；`simulator.py:411-426` 用 `(prev_close_ms, cur_close_ms]` 且对 pending 同 bar 成交的仓位也循环 funding，二者在 entry/exit bar 可能差一笔结算。
   - **`label_max_hold_bars` 只在 labels 生效**：`labels:100,201,253` 使用 `cfg.walkforward.label_max_hold_bars`，`simulator.py` 没有 timeout；默认 0 暂无差异，但配置 >0 时标签/回测不等价；需同步实现或 `validate()` 限制只能 0。
   - **`funding_complete` 只核对事件“数量”**（`labels:267-271`）；若 rate 缺失/被置零/区间错误仍可能 true；应校验 `ts_event` 覆盖 + rate 有限 + interval 网格，并记录事件级 amount。

5. **Funding 缺失时多处静默 0 / 不 fail-closed**
   - `features/panel.py:182-188`：`_funding_features(None/empty)` 直接返回全 0 特征；`features/panel.py:329-331` 又在建模矩阵把所有 NaN→0；`backtest/simulator.py:80-90` `MarketData.from_panels` 对缺失 funding 填空数组，`:412-426` 遇到空 `ft` 直接 `continue`；`pipeline/e2e.py:114` 才事后 annotate `funding_complete`。
   - `SMCv4Backtester.finalize` round dict（`simulator.py:264-294`）不含 `funding_complete`，而 `walkforward.py:141` `fold_summary` 依赖 `r.get("funding_complete") is False`：若直接对 simulator rounds 调 `fold_summary`，缺失键会得到 0 → `gate_verdict` 的 `funding_complete` 检查形同虚设（pipeline 当前在 `:458/:476` 事后补，但契约 round keys 也没列该字段）。
   - **修正**：`include_funding=True` 时在 data audit/panel/labels/simulator 全链条对缺失/缺口/非有限 funding 抛错或 `funding_complete=False`，simulator round 自带 `funding_complete` 与 `funding_events`；`gate_verdict` 缺少该键时应 fail-closed（`failed_checks` 含 `funding_complete_missing`）。

6. **`round_metrics` / `gate_verdict` 的统计口径与 fail-open**
   - `metrics.py:89-97,124-138`：`max_drawdown/max_drawdown_pct/sharpe/calmar` 基于 OOS rounds 的 `initial_equity + cumsum(net)`；pipeline 当前对连续 span 一次模拟尚可，但若按 fold 汇总（或沿用 02 audit 的 100k 独立切片累计）会产出伪权益曲线（`02_conversation_audit.md:125` 已记录旧 `baseline` 出现 final_equity −184k / 216% pseudo-DD 的教训）。需明确：聚合 OOS 的 maxDD/Sharpe 必须来自**同一连续账户/连续权益曲线**，或改为 per-fold 统计（worst fold/median）并注明；禁止对独立 100k 窗口 cumsum。
   - `metrics.py:192`：`max_drawdown_pct` 与 `gate_cfg.max_drawdown_pct=0.25` 采用**分数**单位（如 0.25=25%），但旧仓库曾出现 2.162 的百分比值（`02:60` 提到 `max_drawdown_pct: 2.162`）；在 contract/config/测试中钉死单位（0.25 fraction）并跨模块测试。
   - `metrics.py:195`：`bootstrap_net_lcb >= min_bootstrap_lcb` 且默认 `min_bootstrap_lcb=0.0`，缺失/0 值可通过；应为 `>` 0 且缺键 fail-closed。`metrics.py:198-205`：`fold_stats=None` 时不经 `positive_fold_ratio`、无 `funding_complete` 检查；contract `:180` 允许 `fold_stats=None` 默认 → fail-open。应强制传 `fold_stats` 或 None 时记失败。
   - `metrics.py:36-63` `bootstrap_lcb` 以 **5 笔 round** 为 block，不按月份/时间聚类；与 `02:122,129` 要求的 month-clustered bootstrap 不符；增加 `bootstrap_lcb_month` 或按 exit month 重采样。

7. **`pipeline/e2e.py` 在 `val_sufficient=False` 仍用未验证阈值门控 test**
   - `pipeline/e2e.py:405-445`：只要 `len(train_df) >= min_train_samples` 就训练、发布、用 `bundle.threshold` 对 `test_df` 生成 `sig_map`；`models/meta_label.py:118-130` 当 `val_trades < min_val_trades` 返回 `threshold=min(grid)=0.40, val_sufficient=False`，pipeline 未检查 `val_sufficient`。
   - **修正**：`if not val_info["val_sufficient"]` 则该 fold 不产 B1 信号（B1 abstain），记录 `status="insufficient_val"`；不要把未通过验证的阈值当有效门控。另：`test_mask = (ts >= test_start) & (ts < test_end)`（`pipeline:397`）不过滤 `filled/valid`；对**推理**可以（未知结果），但要与训练样本定义区分并在文档中写清；至少确保 `outcome` 不被用于 `test_df` 特征。

8. **数据快照/新鲜度未 pin；HTF 与 15m 结束时间不一致**
   - `data/bybit.py:216-278` `audit_universe` 只报 rows/ranges/gaps，不输出 SHA-256/文件内容 hash；`03_bybit_data_scout.md` §2 证实 `manifest.json`/`audit_report`/`defects.json` 仍为 2026-12-21 旧快照（rows 175,295），而磁盘 15m 已 175,493 并刷新于 12-23/24；`refresh_funding_summary.json` 仍写 1,410/2025-09-10。
   - 实盘/工程影响：本机实测 15m last close **2026-12-23 20:45 UTC**，1h last close **2026-12-22 15:00**，4h **2026-12-22 12:00**，30m **2026-12-21 19:00**；而 `e2e_bybit.yaml:70` `end=2026-12-24`：末尾约 1.5 天的 15m 候选的 1h/4h 特征会 `merge_asof` 到更早的 HTF bar（虽因果但已 stale，未标记）；末 fold（第 13 个，2026-10..12）被 `walkforward.py:61` clamp 成 partial。
   - **修正**：`audit_universe` 增加每文件 sha256/row/range/gap 及与 pin manifest 对比，`data_manifest.json` 记录；增加 `htf_stale` 检测或统一将 `walkforward.end` 截到所有必需 TF 的公共 last close（或明确刷新数据并重跑）；对 partial fold 标记 `partial=True` 或在 `generate_folds` 排除不足整窗的 fold（否则 gate 的 OOS 统计会混入不完整窗口）。

### P1（特征/模型/配置/风控/接口一致性）

9. **`warmup_bars=120` 未使用，`ready` 与特征窗口不匹配，NaN→0 掩盖缺失**
   - `config.py:50`/`e2e_bybit.yaml:27` 定义 `warmup_bars: 120`，grep 无实现引用；`features/smc.py:119` `ready = arange(n) >= max(atr_slow, ema_slow, vol_sma)+5` = 索引 55；但 `features/panel.py:40-47` 含 `ret_96`/`rvol_96`（需 96 bar）、RSI/MACD/BB 需 20+ bar，HTF 特征也需 warmup。实测 `build_candidates` 共 10,405 行，首批候选 `bar_idx` = BTC 112、ETH 67、BNB 62（<96），`build_candidate_matrix`（`panel.py:329-331`）把 NaN/inf→0。
   - **修正**：候选/样本必须要求 `bar_idx >= max(ready, warmup_bars, max_feature_window)`；或 `build_candidate_matrix` 对缺特征行显式 `valid_feature=False` 并丢弃（训练/推理都不得静默 0）；`DataConfig.warmup_bars` 必须生效并测试。注意 `ready` 与旧 `smc_core.py` 的流式 `len >= 55` 有 1 bar 偏移（`smc_core.py:72`），应加入 parity 测试。

10. **特征/因子评测口径**
    - `features/panel.py:77,352` 模块级 `FEATURE_NAMES = feature_names_for(E2EConfig())` 只反映默认配置；若 YAML 改 `higher_timeframes`，默认全局仍含旧列，`factor_eval.py:46` 默认用 `FEATURE_NAMES` 会错；从 `cfg` 始终传 `feature_names_for(cfg)` 并去掉/更新全局常量。
    - `features/factor_eval.py:39-106`：`ic_mean` 是每 symbol 一个 IC 再平均（只有 3 个样本），`ic_ir = mean/std` 实际是跨 symbol 而不是跨时间；`t_stat` 用 pooled n 近似；作为诊断可以，但不要按“因子 IC_IR”对外报告强结论，建议按时间分块/滚动 IC（SMC-E2E `evaluation` 的做法）并标注样本量/窗口；`fwd` 用 close-to-close 未来收益，未扣成本/资金费，仅 screening 用途。

11. **`config.py` 缺语义校验与若干健壮性**
    - 无 `validate()`：不检查 `universe.symbols` 是否恰为 BTC/ETH/BNB、是否混入 SOL/重复、`min_score` 是否覆盖所有 symbols、`tp1_fraction∈(0,1)`、`tp1_r/tp2_r/sl` 合法、fees≥0、`walkforward.end > start` 且小于数据范围、`include_funding` 与 funding_root 存在、`label_max_hold_bars` 与 simulator 一致、`model.threshold_grid` 非空且 [0,1]。
    - `from_dict` 中 scalar `min_score` 展开用 `DEFAULT_SYMBOLS`（`config.py:236-238`）而不是配置的 `universe.symbols`；若 universe 改变会错键；应使用 `kwargs["universe"].symbols` 或先解析 universe。
    - `DEFAULT_DATA_ROOT` 在 `config.py:16` 与 `data/bybit.py:34` 重复；`data/bybit.py:146` 直接调用 `load_bars(..., data_root=None)` 不读 `BYBIT_DATA_ROOT`，只能靠 `load_config`；建议单一常量/统一 env fallback，避免漂移。
    - `E2EConfig`/config frozen 但 `min_score`/`instrument_ids` 是可变 dict，非深冻结；`config_hash` 未包含 git sha、数据文件 sha、baseline_id；建议 manifest 记录全部。
    - `load_config` 的 `default_config().to_dict()` 合并顺序：YAML 硬编码 root 会先覆盖 env 解析值，再在 `:287-295` 仅当 env 存在时恢复；本机验证 `BYBIT_DATA_ROOT=/tmp/custom_root` 有效，但逻辑脆弱，建议 YAML 不写死或先 merge 后再统一 resolve env。

12. **Risk/Simulator 细节**
    - `risk/engine.py:193-211` `pre_trade_check` 只查 halted/数量/名义，不查 `can_enter`（cooldown/day_halt/position/concurrent）；若被外部 adapter 使用会绕过每日亏损/连亏冷却；在 `pre_trade_check` 或上层强制执行。
    - `simulator.py:295` `finalize` 对 `boundary_close=True` 的强制平仓也调用 `risk.on_round_closed`，计入 3 连亏/当日亏损/冷却；窗口末强制平仓不是策略退出，应按 `boundary_close` 传 `update_streak=False` 或单独处理（`RiskEngine.on_round_closed` 已有 `update_streak` 参数但未传）。
    - `risk/engine.py:65-86` `split_exit_qty` 在 `min_qty` 级别 `qty <= min_q` 时返回 `(q,0)`（100% TP1），而 `labels/triple_barrier.py:143-145` 固定按 `tp1_fraction=0.50` 分两腿；小账户/最小下单量下标签与回测不一致；此外 `tp2 = round((q - tp1)/step)*step` 可能留下未分配余额（`tp1+tp2 < q` 时 `qty_total` 被缩小）。需统一拆分函数并测试 min_qty/boundary 情形。
    - `simulator.py:491-527` 的 batch sizing `risk_budget = free * risk_pct * (w * x)` 与契约 `calc_order_qty` 的单一 `risk_pct` 公式不同；`w*x` 在候选分数不均/并发上限截断/跳过 minNotional 时可让单笔风险预算 >1%；且 `free` 用 `entry_px` 估算保证金、非 mark；虽与 `bybit_lab/smc/simulator.py:544-567` 一致，但应在 contract 明确“batch 缩放公式”并测试总风险上限，或统一调用 `calc_order_qty`。
    - `simulator.py` `process_exits` 的 post-TP1 `breakeven_after_tp1` 逻辑与 labels 一致（全 taker、SL 先于 TP 冲突）；`tp1_filled`/`tp1_qty` 已用 `split_exit_qty`；但 `try_fill_pending` 未处理跳空开盘的成交价改善（始终按 `po.price` 成交），与旧 `bybit_lab` 一致，作为已知近似写入报告即可。

13. **模型/Registry/Execution 接口**
    - `models/meta_label.py:159-180` 同时设置 `subsample`+`bagging_fraction`、`colsample_bytree`+`feature_fraction`（LightGBM 别名重复，虽无害但冗余）；无客/样本权重（unique/recency）；`_matrix` 又 NaN→0（与 panel 双重掩盖）；`choose_threshold` 的 `threshold_metric="net_pnl"` 实际累加 `net_r`（`:100-101`），命名/单位需明确；`train_meta_label` 无 early stopping/val eval 以避免 150 棵树过拟合。
    - `models/registry.py:85-104` `publish` 未做原子目录切换/未限制文件大小；`pipeline/e2e.py:431-434` 捕获 `FileExistsError` 后 `pass`，同一 out 目录重跑会静默沿用旧 fold 产物（可能和本次 config_hash 不一致），应改为每次新 out 或校验 manifest/config_hash 后拒绝复用。
    - `execution/bybit.py:52-65` 与 `data/bybit.py:37-56` 各自实现 `normalize_symbol`（重复逻辑，漂移风险）；`:214-223` GET 签名用 `urlencode(params)`，但 `transport` 收到 dict，后续如果改 transport 的编码顺序可能签名不匹配；`BybitV5Client` 默认 `dry_run=True` 但 `get_*` 仍走真实 network（仅 tests 注入 transport 才无网），在单测/文档中需要强调；`DemoExecutionAdapter` 未见完整审阅（文件只看到 1-240 行），上线前按 SMC-E2E live guard 模式补 `E2E_DEMO=1`/`E2E_ALLOW_LIVE=1` 双闸与拒绝非 alnum client_order_id 测试。
    - `types.py:36-37` `Bar.close_ms` 固定 `BAR_MS`（15m），只适合 15m bar；若复用 Bar 表示 1h/4h 会错，加 `tf_ms` 或取消该属性。

14. **文档/协议残留**
    - `E2E_CONTRACT.md:148` 的 `simulate_trade` 签名、`:180` 的 `gate_verdict(..., fold_stats=None)` 默认、`:185-186` 的 `matured_mask` 定义与实现不一致，需同步；contract 未声明 `exit_fill_model`、`funding_complete` 在 simulator round 的字段、`baseline_id`、partial fold 标记。
    - 旧文档仍含与当前事实相反的数字：`SMC-E2E/docs/E2E_ARCHITECTURE.md:25-32` / `ml/README.md` 说 funding 从 2025-09-10；`SMC_v5_for_BYBIT/bybit_lab/README.md:6` 说 175,295 bars 到 2026-12-21；`SMC_v5` `specs.py:23` 仍含 SOL；`02_conversation_audit.md:71,74-76,104-109` 列出的不可复用结论（73.05% IS、29-block pair、demo 16 round、Nautilus parity、GAMMA exact 数字）不得再引用；新 E2E 报告应引用这次独立重算数据。

---

## 3. 最终可执行建议（建议按顺序执行）

1. **先冻结基线身份**：`E2EConfig` 增加 `baseline_id`（`v4_log_run`=`u_max 0.35/c_max 0.40`，`v4_1_frozen`=`0.30/0.30`，两者都保留 `tp1 50%+BE, TP2 2.0R, max_concurrent=3` 的 v4 几何），YAML 显式写 `baseline_id`，`validate()` 断言；`run_e2e` 对两个 baseline 各跑一次并在前后报告对比，禁止静默切默认。
2. **修 walk-forward 的泄漏/边界**：`generate_folds` 在 train→val、val→test 各插 `purge+embargo` 间隔；`matured_mask` 默认 `require_valid=True` 并在 val/test 选择中强制 `outcome_close_ms <= cutoff`；把 `embargo_bars`、`require_valid` 写进 contract + 测试；处理第 13 个 partial fold（标记/排除）并增加锁定 holdout（如 2026-01..2026-12）或至少预注册+月聚类 bootstrap。
3. **统一 label/backtest/实盘同一条交易路径**：抽一个 `simulate_exit_path` 供 `labels/triple_barrier.py` 与 `backtest/simulator.py` 共用（入场 bar 时间、exit-bar funding、SL-first/TP1 50%+breakeven/TP2、taker 费率、funding 窗口）；修 `simulate_trade` 签名与 contract 对齐；`simulator` round 写入 `funding_complete`；`include_funding=True` 时 funding 缺失 fail-closed（panel/audit/gates 全链路），禁止 `NaN→0` 掩盖。
4. **门禁与指标加固**：`round_metrics` 的 maxDD/Sharpe 明确基于连续同一账户曲线（或 per-fold 报告），禁止跨独立 100k 窗口 cumsum；`gate_verdict` 强制 `fold_stats`、`bootstrap_net_lcb > 0`、`funding_complete` 检查，缺键 fail-closed；`max_drawdown_pct` 单位统一为 fraction；阈值预注册并收紧到 PF≥1.2、maxDD≤20%、month-cluster LCB>0、Sharpe>0，报告只用扣费后净 EV/net PnL 为主、胜率为辅。
5. **修特征 warmup 与数据快照**：`warmup_bars` 生效（候选需 `bar_idx >= max(55/ready, 120)` 且特征全 finite，否则丢弃并计数）；`audit_universe` 输出每文件 sha256/row/range/gap 并与 pin manifest 对比；对 1h/4h/30m 落后于 15m 的时段做 `htf_stale` 检测或截断 `walkforward.end`（当前 12-23 20:45 15m vs 12-22 12:00 4h）；刷新数据后再跑正式结果。
6. **修 config/contract 一致性**：增加 `config.validate()`（3 symbols/无 SOL/单位范围/fees/window/ funding 存在性）；`min_score` scalar 按配置 symbols 展开；`DEFAULT_DATA_ROOT` 单一来源；`simulate_trade` 签名、`exit_fill_model: market`、`baseline_id`、`funding_complete` 字段、`gate_verdict` fail-closed 语义写入 `E2E_CONTRACT.md`；修复 `_funding_features`/panel 的零填充。
7. **模型侧**：在 v1 保留 B0/B1 的同时，给 meta-label 加 `net_r` 幅度目标或 cost-sensitive 权重、样本质心唯一性权重与概率校准；`val_sufficient=False` 时 fold 不产 B1 信号；若需要“model evolution”，再加第二模型族/超参臂并在 val 上选择，所有试验记录到 ledger（计 N）；B0/B1 结果必须诚实标注为研究态，禁止自动 promotion。
8. **执行/文档收尾**：`RiskEngine.pre_trade_check` 纳入 cooldown/day_halt/并发检查；`boundary_close` 强制平仓不计入连亏冷却；`split_exit_qty` 与 labels 拆分统一并测 min_qty；registry 重跑不静默复用旧 fold；文档更新 stale funding/lake/SOL/旧结论（73% IS、pair protocol、demo 16-round、Nautilus parity 等）并在报告开头记录 `baseline_id`、`config_hash`、数据 sha、fold 边界与 `funding_complete` 统计。

---

### 只读验证记录（本轮）

- 读取：`02_conversation_audit.md`（143 行，含 H1–H11 与约束 §5）、`03_bybit_data_scout.md`、`E2E_CONTRACT.md`、`configs/e2e_bybit.yaml`、`smc_e2e/config.py`，以及当前 `smc_e2e/{data,features,labels,backtest,evaluation,risk,models,pipeline,cli,execution}` 实现快照。
- 命令核验：`load_config` 得 `symbols=(BTCUSDT,ETHUSDT,BNBUSDT)`、`u/c=0.30/0.30`、`max_concurrent=3`、`config_hash` 正常；`BYBIT_DATA_ROOT` 环境覆盖生效；`generate_folds` 得 13 folds，首两/末两 fold 均为 `val_start==train_end`、`test_start==val_end`，末 fold `test_end=1798070400000`（2026-12-24）而实际 15m 最后 close 为 2026-12-23 20:45；全库 `embargo_bars` 仅在 config/types/yaml 出现、`warmup_bars` 仅在 config/yaml 出现；全样本候选 10,405 行，最早候选 `bar_idx` BTC=112、ETH=67、BNB=62（均早于 `ret_96`/`rvol_96` 所需 96 bar）。未修改任何仓库/数据文件，未跑训练/回测。
