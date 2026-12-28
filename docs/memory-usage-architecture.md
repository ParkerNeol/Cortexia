# 记忆应用层架构（Memory Usage Architecture）

## 一句话

现在的记忆系统是一条「检索 → 注入」管道，停在「发现」。这份设计补上「引用 → 应用 → 回馈」三件事，让记忆真正改变输出，而且可观测、可纠错、能学习。

## 1. 问题陈述

现状的四个缺口：

- 注入的是 60 字摘要 + `[mN]` 句柄，分辨率不够推理，模型要么复述一句要么无视。
- 没有使用信号：系统不知道哪条记忆影响了这次回答，无法据此加固或淘汰。
- 没有冲突和时效处理：旧记忆、互相矛盾的事实会悄悄带偏回答。
- 记忆不绑定动作：写进 prompt 的文字不会约束工具参数或任何决策。

结论：发现做成了 RAG over 链图，确实只停在发现；使用缺的是「够分辨率的注入 + 应用到决策/动作 + 用量反馈」这三样。

## 2. 设计原则

1. 可观测优先：先能测出「用没用」，再谈让它用对。
2. 不靠模型自觉：默认用后验归因，不要求模型每轮主动 cite；只有高风险才强制显式绑定。
3. 记忆分级：事实 / 偏好 / 约束是结构化、可绑定的；叙事 / 情绪是软记忆，只注入不绑定。
4. 冲突显式化：宁可在上下文里标「矛盾待定」，也不要静默注入最新一条。
5. 反馈回发现：用量信号回流到召回排序和晋升 / 退役。
6. 全部可降级：任何新环节失败都退回现状，不拖垮聊天。

## 3. 五个组件

### 3.1 记忆包 Memory Pack（`cortexia_memory_pack.py`）

把召回候选转成结构化对象再注入，替换现在的裸文本拼接。

单个记忆对象字段：

```
ref            # m3，会话内句柄，打开全文用
memory_id      # mem_20260105_2 或链尾 id，稳定主键
kind           # fact | tail | note | preference | commitment | binding
title
usable         # 2-4 行可直接推理的要点（不是 60 字摘要），来自事实正文/链尾内容
confidence     # stated | inferred
lifecycle      # long | task | turn
age_days
expires
status         # active | stale | tentative | conflict
conflicts_with # [m7] 成对矛盾
source         # chat:<sid>@date
why_surfaced   # topic / semantic / pin / binding / recent
```

注入渲染成三块，顺序固定：

1. 必须遵守（hard）：stated 的偏好 / 约束 / 生效绑定，带 memory_id。命中就高置信注入，finalize 会查有没有被无视。
2. 可用记忆（soft）：facts / tails，带 id、status、比原来更长的 usable 要点；要全文走 `memory_open`。
3. 待定 / 矛盾：candidate / tentative / conflict，要求先澄清或二选一，不当作事实直接用。

### 3.2 应用追踪 Application Tracker（`cortexia_memory_usage.py`）

每轮结束后台跑一次，归因：哪些被注入的记忆真的被用了、怎么用（当事实 / 当偏好 / 当约束）、哪些被忽略、有没有未解决冲突。

- 归因手段：先规则（数字、专有名词、关键约束是否出现在回答或工具参数里），命不中再走 fast 档 LLM judge 兜底；按 `(question, answer)` 哈希缓存，避免重复调。
- 两条落盘：
  - `.cortexia/memory_usage.jsonl`：每轮一条明细。
  - `.cortexia/memory_utility.json`：按 memory_id 聚合 `{surfaced, used, helpful, contradicted, last_used, posterior}`，用 Beta 后验（复用 `cortexia_experience` 的结算模式），后验均值作 utility，低样本默认 0.5。

这是整个架构的观测底座：没有它，后面全是拍脑袋。

### 3.3 一致性与时效闸门（折叠进 Pack）

注入前对每条候选先过闸：

- 时效：`lifecycle=task` 且 `expires` 已过 → `status=stale`，不进「可用」，最多进「待定」提示一句。
- 冲突：同主题两条 active 事实相似度落在 `[0.5, FACT_DEDUP_THRESHOLD)` → 标 `conflict`，成对呈现，要求选高 confidence / 新日期的，或者问用户。
- 置信：`inferred` / `candidate` → `tentative`，显式标注「未经确认」。
- 溯源：带 source 日期，帮模型判断新旧。

### 3.4 记忆-动作绑定 Memory Bindings（`cortexia_memory_bindings.py`）

「可执行记忆」：直接约束工具参数或决策，而不是靠模型记得去遵守。

数据 `.cortexia/memory_bindings.json`，声明式、可人工审阅：

```
{
  "id": "b_pcb_layers",
  "when": {"topic": "hardware/pcb", "tokens": ["布线", "pcb", "板"]},
  "target": {"tools": ["pcb_route"], "param": "layers"},
  "constraint": {"kind": "enum", "value": 2},
  "source_memory": "mem_20260110_1",
  "enforcement": "block"        // block | warn | inject
}
```

在 `WorkspaceToolContext.execute_one`（`cortexia_workspace_tools.py:1461`）分发前、permission 之后应用：

- `inject`：把约束拼进工具结果前置提示，模型改参前能看到。
- `warn`：参数违规 → 放行但 `_meta.warnings` 标一条。
- `block`：参数违规且无显式 `override(reason)` → 拒绝，要求说明理由再放行。

真实样本：两层板默认 → `pcb_route.layers`；升四层必须显式 confirm。这条其实已经是用户记忆里的硬规则，现在是靠模型自觉，绑定层把它变成强制的。

绑定只来自显式数据文件（人工或模型登记、可审阅），绝不静默自动生成。

### 3.5 用量加权召回 Usage-weighted recall

`ChainGraph.recall` 和语义选择的最终分乘 `f(utility)`：

- used + helpful → 提升。
- 反复 surfaced 但长期 ignored 且 age 大 → 降权（只降权不删除，防误伤）。
- 样本不足（< 3 次 surfaced）不动，保持现状。

这样「使用」的反馈真正回流到「发现」，系统逐步学到哪些记忆值得捞。

## 4. 数据模型（贴合现有）

- Fact 已有 `id=mem_xxx / topic / confidence(stated|inferred) / lifecycle(turn|task|long) / expires / candidate / pinned`，Pack 直接复用，不新增落盘格式。
- Memory refs `[mN]` 已有 `register/resolve`，Pack 在 ref 上挂 `memory_id` 和 `status`。
- utility 表见 3.2。

## 5. 单轮数据流

```
recall（链图/语义/事实/承诺，现有）
  → pack（过一致性+时效闸门，分 hard/soft/待定）
  → 注入上下文
  → 模型回答 + 工具调用（bindings 在 execute_one 处强制执行）
  → finalize gate（硬约束被无视 / 未解决冲突 → nudge 重生成一次）
  → 后台 usage tracker 写账本、更新 utility
  → 下一轮 recall 读 utility 加权
```

## 6. 接入点

- `_build_memory_context`（`cortexia_api.py:1239`）：各 policy 分支改调 pack 渲染；Pack 保留旧文本输出格式作兼容开关。
- `_semantic_context`（605）/ `_chain_context`（473）：返回带 `memory_id/status` 的对象，不只是 text + ids。
- `_finalize_chat`（3188）：加 finalize gate 检查 + `_spawn_background` 调 usage tracker（仿 `_update_session_memory`，3224）。
- `execute_one`（`cortexia_workspace_tools.py:1461`）：加 `binding.apply` 钩子，位于 permission 之后、dispatch 之前。
- `cortexia_llm_ops`：新增 `memory.usage_judge` / `memory.consistency_check` 两个操作，可在设置页单独配模型。

## 7. 分阶段落地

- Phase 0 观测（不改行为）：Pack 结构化注入 + usage tracker + ledger + health 指标。目标是把「用没用」变成可测数字。
- Phase 1 守规：一致性 / 时效闸门 + finalize gate（stated 硬约束被无视时 nudge 一次）。
- Phase 2 绑定：bindings registry + execute_one 钩子，先做 2-3 个真实约束（两层板、器件封装、禁写路径）。
- Phase 3 学习：utility 加权召回 + 与 candidate 晋升 / 退役联动；接 eval 基线回归。

每阶段结束跑 `eval/recall_cases.json` 回归，召回 hit@k 不许倒退。

## 8. 指标 / 健康检查（`health-check` 增一节）

- 记忆利用率 = used / surfaced（迭代目标：持续上升）
- 硬约束遵守率 = 未违反轮数 / 触发轮数
- 陈旧注入率 = stale 记忆被注入的次数（目标 0）
- 冲突未解决率
- recall hit@k 不倒退

## 9. 边界与不做

- 软记忆（情绪 / 叙事）只做高分辨率注入，不做绑定：没法客观验证「用了没」。
- 后验归因有噪声，低样本只做温和降权，不据此做删除 / 强改。
- 绑定只覆盖结构化、可参数化的记忆，不追求覆盖全部记忆。
- 一切新环节失败降级到现状，聊天链路不受影响。

## 10. 验收

Phase 0 上线后，用一周真实会话对比 `used/surfaced`、硬约束违反次数、陈旧注入次数；与改造前基线比，利用率上升、违反和错误注入下降即通过。完整闭环再进 Phase 1。

## 11. 落地状态（2026-12-28，四阶段已打通）

| 阶段 | 内容 | 落点 |
|------|------|------|
| Phase 0 观测 | 结构化记忆包 + 应用追踪 + 账本/utility + 健康检查指标 | `cortexia_memory_pack.py`、`cortexia_memory_usage.py`、`cortexia_health.format_memory_usage` |
| Phase 1 守规 | 时效/冲突/置信闸门 + finalize 硬约束检查（默认只记录，`config.memory_usage.enforce_nudge=true` 才补提醒） | `pack.annotate/render_facts/constraint_misses`、`cortexia_api._track_memory_usage` |
| Phase 2 绑定 | 记忆-动作绑定 registry，工具执行前 block / warn / 补默认值 | `cortexia_memory_bindings.py`、`WorkspaceToolContext.execute_one` |
| Phase 3 学习 | utility 加权召回（样本 <3 恒为 1.0） | `cortexia_chain.recall` + `usage.recall_weight` |

接入点：`cortexia_api._build_memory_context`（begin_turn + 事实块改 pack 渲染）、`_semantic_context` / `_chain_context`（note_tail 登记 surfaced）、`_finalize_chat`（闸门 + 用量追踪）、`cortexia_session_extract.collect_facts`（结构化事实，供 pack 复用）。

测试：`python tests/test_memory_usage_arch.py`（16 项，usage/pack/bindings 全覆盖）。既有 `tests/test_tool_runtime.py` 30/30、`cortexia_recall_eval.py` 无回归。

默认行为：绑定文件缺失时 fail-open（不拦任何工具）；finalize nudge 默认关；所有新环节异常都降级到原逻辑。

最后校验: 2026-12-28
