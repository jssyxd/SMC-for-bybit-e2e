# OMP session logs (agent conversations)

完整开发/审计会话的转写（HTML，自包含、可离线打开；自渲染、脱敏处理，长工具输出折叠）。

| 日期 (UTC) | Session | 内容 | HTML |
|---|---|---|---|
| 2026-12-14 | `01a2703a` | v5 实盘参数复盘、TP1 30% / TP2 70% 变体回测、逐笔对账、上传本会话 | [`2026-12-14_omp_session_01a2703a.html`](2026-12-14_omp_session_01a2703a.html) (md: [`2026-12-14_omp_session_01a2703a.md`](2026-12-14_omp_session_01a2703a.md)) |
| 2026-12-21 | `01a265db` | 仓库复审（v5 热更新）、实盘记录核对、训练流程分析、每 3/9 天重训评估、TP2 taker 模拟、15m 双文件同步 | [`2026-12-21_omp_session_01a265db.html`](2026-12-21_omp_session_01a265db.html) |
| 2026-12-24 | space conversation | 前序 SMC / E2E / scaling law 完整对话归档 | [`2026-12-24_space_conversation_full.html`](2026-12-24_space_conversation_full.html) |
| 2026-12-26..27 | `01a2b2b4` 等 | 本工作区 SMC_v4 → Bybit E2E 改造、多 agent 讨论/审计、滚动 2m Sharpe 优化与本次推送 | [`../DEVELOPMENT_CONVERSATION.html`](../DEVELOPMENT_CONVERSATION.html) |

## 专题对话摘录

| 日期 (UTC) | 主题 | 记录 |
|---|---|---|
| 2026-12-21 | Bybit/OKX 4 笔连续 SL 判分差异分析（含 OKX 实盘日志与 Bybit 公共 K 线重建对照） | [`2026-12-21_bybit_okx_4sl_dialogue.md`](2026-12-21_bybit_okx_4sl_dialogue.md) |

> 生成：`python3 scripts/session_jsonl_to_html.py <session.jsonl> <out.html>`
> （source: `~/.omp/agent/sessions/-桌面/<ts>_<session-id>.jsonl`）。
>
> 本工作区会话（2026-12-26..27）使用仓库内
> `python3 scripts/render_session_html.py <session1.jsonl> ... -o docs/DEVELOPMENT_CONVERSATION.html`
> 生成；HTML 自包含、敏感信息脱敏、长工具输出折叠，可离线打开复现开发过程。
