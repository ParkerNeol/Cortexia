# 长程任务运行时（Long-Horizon Task Runtime）

状态：已实现（2026-12-25）。目标是把“一个目标跨多轮、多工具、几十分钟”的任务从聊天
上下文里提出来，落成可持久化、可检查、可续跑、可验收的状态对象，解决自主性、稳定性、
自适应性的三个短板。

## 1. 要解决的问题

| 问题 | 表现 | 运行时对策 |
|------|------|------------|
| 目标漂移 | 聊到中段忘了原始约束、开始做偏 | goal / constraints / acceptance 每步重新注入简报 |
| 上下文丢工作 | 压缩或重启后不知道做到哪 | 检查点落盘，`task_resume` 从磁盘恢复 |
| 假完成 | 只汇报、没交付，或差一项就说完成 | 验收闸门：required 验收全过才允许 done |
| 卡住空转 | 同参数反复失败、无进展还在探索 | 看门狗 + 失败策略 + 重规划/阻塞 |

## 2. 数据模型

任务存 `.cortexia/tasks/<task_id>.json`，原子写入（临时文件 + `os.replace`），带
`revision`。终态 `done / cancelled / failed`；活动态 `planning / executing / verifying /
blocked / replanning`。

关键字段：
- `goal` / `title` / `constraints`
- `milestones[]`：id / title / status(pending|active|done|blocked) / depends_on / acceptance / evidence
- `acceptance[]`：type=file_exists / file_nonempty / file_contains / json_field / command / manual
- `budget`：max_steps / max_tool_calls / max_wall_seconds / max_tokens
- `checkpoints[]`：summary / next_actions / artifacts / status
- `artifacts[]` / `decisions[]` / `facts[]` / `failures[]` / `blockers[]`
- `recent_tools[]` / `no_progress_steps` / `last_progress_at`
- `session_id` / `chat_task_id` / `auto_created`

所有读写函数接受 `root`，默认工作区根；测试与 eval 用临时目录，互不干扰。

## 3. 工具面

`plugins/task-runtime/` 注册 13 个工具（全部 v2 元数据，写工具拿 `tasks:store` 锁）：

| 工具 | 作用 | risk |
|------|------|------|
| `task_create` | 建任务，可带约束、里程碑、验收、预算 | normal |
| `task_plan` | 补/改里程碑与验收，blocked 任务重规划后回到 executing | normal |
| `task_status` | 读完整状态、简报、验收报告 | readonly |
| `task_list` | 按状态/会话找任务 | readonly |
| `task_checkpoint` | 存进展、下一步、产物、决策，可同时更新里程碑 | normal |
| `task_resume` | 重新加载未完成任务，返回简报和验收缺口 | readonly |
| `task_note` | 黑板：fact / decision / failure / blocker / artifact | normal |
| `task_evidence` | 给验收项补证据并标记通过/不通过（manual 只能这样过） | normal |
| `task_milestone` | 更新里程碑状态 | normal |
| `task_verify` | 跑全部验收，写回结果，不改终态 | high |
| `task_complete` | 验收闸门，全过才 done，否则返回 remaining | high |
| `task_block` | 标记阻塞，写原因和需要什么 | normal |
| `task_cancel` | 取消任务 | normal |

`task_verify` / `task_complete` 是 high，命令型验收会实际跑 shell；路径型验收被限制在
工作区内，防越界读取。

## 4. 与工具循环的集成

`cortexia-ai.run_tool_loop` 新增可选回调，不影响旧调用：
- `task_brief_fn`：每一步把任务简报拼到 system prompt 末尾，压缩后仍能重建。
- `task_observe_fn`：每个工具结果后记录进展/失败；只读成功不算实质进展，写工具、产物、
  证据才算。达到阈值时返回反思/换策略提示。
- `task_gate_fn`：模型想结束时检查验收闸门，未过且有剩余空间就拉回继续（最多 2 次）。
- `task_checkpoint_fn`：上下文压缩前、墙钟预算耗尽时自动落检查点。
- `task_budget` / `max_tool_calls`：任务预算抬高步数/调用上限，墙钟预算到点强制收尾。

`cortexia_api._process_chat_inner` 在路由后调用 `attach_for_chat`：已有活动任务就挂上；
强长任务信号自动建一个；初始 `task_state` 通过 SSE 推给桌面工作台。自动建的任务如果
整轮没进入任务流程（没用任何 `task_*` 工具、仍是 planning），会取消掉，避免污染后续。

`task_state` 事件带紧凑任务快照（含 gate 摘要）；桌面 `chat-stream.ts` / 会话页工作台
已能显示任务 id、状态、未完成项和无进展步数。

## 5. 看门狗与失败策略

- 连续 `no_progress_warn=3` 次没有新增证据/产物：提示停下来反思目标、进度、约束和下一步。
- 连续 `no_progress_escalate=6` 次：要求重规划或说明阻塞，`should_replan=True`。
- 同一工具同一错误码连续失败：第 1 次给策略，第 2 次起明确禁止原样重试。
- `FAILURE_PLAYBOOK` 覆盖 BUSY / EXTERNAL_UNAVAILABLE / NOT_READY / TIMEOUT /
  BUDGET_EXCEEDED / DENIED / INVALID_ARG / VERIFY_FAILED / PARTIAL / EXTERNAL_ERROR / INTERNAL。

## 6. 验收闸门

- 启动时所有里程碑必须 `done`；所有 required 验收必须通过。
- 只有目标、还没拆计划时返回 `should_continue=False`，提示先 `task_plan`，不逼模型空转。
- `task_complete` 未过返回 `ok=false`、`error_code=VERIFY_FAILED`、`remaining`，任务保持
  `verifying`（或原 blocked），不能强行 done。
- manual 验收只能由 `task_evidence` 标记；文件/命令类每次 `task_verify` 都会重新检查，
  不会被旧标记糊弄。

## 7. 配置

`.cortexia/config.json` 的 `task_runtime` 可覆盖：
```json
{"auto_create": true, "auto_create_min_chars": 80,
 "no_progress_warn": 3, "no_progress_escalate": 6,
 "max_checkpoints": 30, "max_recent_tools": 40,
 "max_failures": 30, "active_ttl_days": 14}
```
长任务是否自动建由 `looks_long_horizon` 判断：硬件设计、端到端/全流程/逐步/重构/迁移等
强信号，或足够长且带操作动词的请求。短追问复用当前活动任务，不重复建。

## 8. 评测

`python eval/long_task_cases.py`：7 个离线固定用例（完成闸门、约束保持、瞬时恢复、
持续失败重规划、重启续跑、无进展看门狗、预算检查点），写
`eval/long_task_report.json`，默认与旧报告对比 baseline delta。当前 7/7。

`python -I tests/test_task_runtime.py`：9 组单测，覆盖持久化、简报、里程碑/验收、
检查点恢复（含里程碑同时更新）、看门狗/失败策略、命令验收、自动挂任务、插件工具往返、
工具循环任务钩子（简报注入/看门狗消息顺序/闸门拉回/自动检查点）。

## 9. 边界与后续

- 现在任务挂载按会话 + 强信号判断，不做语义级“这是不是一个目标”的 LLM 判定；误建靠
  自动取消兜底。
- 验收里的 command 会执行 shell，风险等级 high，需要审批或 trust 模式；下一步考虑把
  命令限定成任务创建时登记过的白名单。
- 检查点恢复只恢复任务对象；聊天上下文仍由链图/会话历史上文恢复，两者互补。
- 后续可做：里程碑依赖的拓扑排序与自动解锁、跨会话任务继承提示、任务级 token/费用预算、
  与外部 agent run 的 job 直接挂接。
