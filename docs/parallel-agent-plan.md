# 多任务并行与外部 Agent 调度方案

目标：Cortexia 同时处理多个任务——用户可以在一个任务执行中布置另一个主题的任务；
同一个任务内部也可以并行派发只读子代理。远期把 WorkBuddy / TRAE 等外部 CLI agent
当成可调度、可验收的执行器，Cortexia 只负责分发、监督和验收。

分两件事，独立推进：

- **第一件（本期）**：子代理并行 + 前端多会话并行。完全在自有代码里，可控，立刻可用。
- **第二件（后续）**：外部 agent 平台适配器。先做单平台最小闭环验证，再决定铺开。

---

## 第一件：多任务并行

### A1. 子代理并行（`cortexia_subagent.py` + `cortexia_api.py`）

**现状**
- `subagent` 工具一次只收一个 `task` 字符串，`run_subagent` 同步执行，跑完才返回。
- 子代理只读（`read_file` / `list_dir` / `glob_files` / `grep_search`），不能再开子代理（`subagent_depth >= 1` 拒绝）。
- 进度事件统一写成 `subagent:<inner>`，没有任务编号。

**改法**
- `SUBAGENT_TOOL_SCHEMA` 保留 `task`，新增 `tasks` 数组：每项 `{task, max_steps?}`。只传 `task` 时按单任务处理。
- 新增 `run_subagents_parallel(items, cfg, tier, make_execute_tool, run_loop, max_steps, max_workers, on_event)`：
  - `ThreadPoolExecutor` 并发，`max_workers` 默认 4，任务数上限 8（超出截断并返回提示）。
  - 每个子代理独立 `WorkspaceToolContext`（只读），互不共享 cwd。
  - 结果按输入顺序返回 `{index, task, ok, summary, steps, error}`。
  - 进度回调带上 `index`（事件 payload 加 `subagent` 字段，工具名仍是 `subagent:<inner>`），前端按编号显示。
- `_run_subagent_tool` 负责归一化输入（`task` / `tasks` 合并）、创建每个任务的只读上下文、透传事件、汇总结果。
- 子代理仍不能开子代理，`subagent_depth` 逻辑不变。
- 主循环等全部子代理返回后再继续下一步；某个子代理失败只影响自己那项，`ok: false` 带回错误。

**风险**
- 并发调用 LLM 会放大瞬时请求数和 token 消耗，用任务数上限 + `max_workers` 控制。
- `cortexia_llm_meter._current_stage` 是全局变量，并发子代理的阶段标记可能串位，只影响日志展示，不阻断功能。
- Esc 中止是全局标志，会同时中止所有子代理，行为符合预期。

**验收**
- 模型调用 `subagent` 传 3 个 `tasks`，三个子代理并行执行并返回各自摘要，总耗时明显小于串行。
- 单个子代理失败不影响其它子代理返回。

### A2. 前端多会话并行（`desktop/src/app/session/`）

**现状**
- `session/page.tsx` 只认 localStorage 里一个 `cortexia.web.session`；点「新会话」直接替换当前会话。
- `chat-stream.ts` 已经是模块级 `Map<sessionId, StreamSnapshot>`，多个会话的流本身互不干扰。
- 后端 `sessions` 是按 `session_id` 隔离的内存字典，`/chat/stream` 各自在线程池里跑，并发请求没有共享锁。

**改法**
- 新增会话清单 `cortexia.web.sessions`（`{id, title, updatedAt}[]`），首次启动时从已有的
  `cortexia.web.messages.*` / `cortexia.web.title.*` 自动补全。
- 抽 `switchSession(sid)`：切换时同步加载该会话的消息、标题、草稿，并按 `getStream(sid)`
  恢复 `sending` / `liveEvents` / `lastProcess`，清空当前会话的错误和待审批状态。
- 头部加会话切换面板：列出最近会话（标题、时间、运行中标记），点击切换；「新会话」改为
  往清单里追加并切过去，不再丢弃旧会话。
- 07:30 自动换会话也走同一套清单逻辑，旧会话留在清单里。
- 全局订阅 `chat-stream` 的流状态，更新清单里的运行中标记（页面只看当前会话，但其它会话的流继续跑，切回去能接上）。
- 清理空壳 / 提取等现有操作不变。

**验收**
- 会话 A 正在思考时，点「新会话」建会话 B 发消息，两个流同时进行；切换回 A 能看到进度和最终回复。
- 重启应用后会话清单和各自消息仍在。

### A3. 单会话多任务 + 工作台（2026-12-20，取代 A2 作为主路径）

**目标**：不需要开多个会话。在同一个会话里连续问多个问题，每个问题一个独立任务同时跑；
会话页顶部「工作台」显示进行中的任务和流式进度；任务完成后回答挂到对应问题下面。

**实现**
- `chat-stream.ts`：状态从 `Map<sessionId, StreamSnapshot>` 改为 `Map<taskId, TaskSnapshot>`，
  taskId = 问题 id（`q_<ts>_<rand>`）。`startStream` 不再覆盖同会话旧流；`listSessionTasks(sessionId)`
  给工作台用；`markTaskDelivered` 防止同一回复重复投递；localStorage 按 task 持久化，整页重载后
  进行中的任务标为中断。
- `session/page.tsx`：用户消息带 `id`，assistant 消息带 `replyTo`；问题按出现顺序编号 #1 #2 …，
  回复上方显示「回复 #N · 原问题摘要」可点击跳回问题；输入框不再因为别的任务在跑而禁用；
  顶部工作台卡片显示问题摘要、当前阶段/最近工具、耗时，可展开看完整事件流；完成后卡片消失、
  回答落到对应问题下并附带可折叠处理过程。
- `cortexia_api.py`：`ChatRequest` / `ChatResponse` 增加 `question_id`，SSE `response` 事件原样带回；
  同一会话并发上限 `_SESSION_CONCURRENCY = 3`（超出排队）；`sessions[sid]["history"]` 读写加
  `_session_history_lock`；同一会话还有活跃任务时 `_prepare_chat` 不 reset 全局 Esc 中止标志。
- BFF `/api/chat/stream` 与 `chatStreamWithCortexia` 透传 `questionId`。

**验证**：同一会话同时发两个 `/chat/stream` 请求，8 秒内都返回且 `question_id` 对应正确；
随后追问历史里两个问题都在。

**后续（未做）**：外部智能体 run 挂到工作台（run 记录加 `session_id`、加 active runs 查询接口、
工作台显示「监督 WorkBuddy：run_id · 已运行 Ns」）；给模型加外派判断提示词与自动验收闭环。

---

## 第二件：外部 Agent 平台调度（后续）

**设想**：本机装有 WorkBuddy、TRAE 等带免费额度的 agent 平台，Cortexia 通过它们的 CLI 派发任务，
监督执行过程并验收最终成果，用户不需要去那些平台操作。

**关键约束**
- **合规与稳定性**：免费额度是给客户端用的，CLI 自动化调用可能违反服务条款、有封号风险；
  CLI 接口不稳定可能随时变更。只走官方 CLI，不做逆向；平台明确禁止自动化就放弃该平台。
- **验收是核心难点**：代码类任务可用 `project_probe` 识别工程类型并跑测试/构建验收；
  调研/总结类任务只能 LLM 评审，可靠性有限，需要标注置信度并允许人工复核。
- **上下文隔离**：外部 agent 看不到 Cortexia 的链图和记忆，任务描述必须自包含；
  结果回收后要消化进链图，避免一次性外包。

**最小闭环（先验证一个平台）**
1. `cortexia_external_agent.py`：平台适配器接口 `dispatch(task) -> run_id`、`status(run_id)`、`result(run_id)`；
   首个实现挑一个 CLI 稳定的平台。
2. 任务以结构化 JSON 落到 `.cortexia/external_runs/<id>.json`，包含任务、平台、状态、日志路径、验收结论。
3. 验收：优先执行客观检查（测试、构建、文件存在性），否则 LLM 评审并记录理由。
4. 结果写回链图/会话记忆；验收失败可重派或标记待人工处理。

**落地状态（2026-12-20）**：已上线，平台只支持 CodeBuddy Code（WorkBuddy CLI），
`cortexia_external_agent.py` + `plugins/external-agent` + `skills/external-agent` + 操作
`external.accept` + `tests/test_external_agent.py`。Trae CN 的 CLI 只能开 IDE 窗口，
记在 `list_platforms` 的 `headless: false`；本机已登录并实测「派发 → 监督 → 客观验收 →
写回链图」和 LLM 评审全通。后续加新平台只需在 `list_platforms/dispatch` 里补适配器。

官方资料见本机 `D:/Desktop/codebuddy-cli-guide.md`（CLI 命令指南）和
`D:/Desktop/agent-sdk-guide.md`（TS/Python SDK）。当前实现走 CLI 子进程（`-p --output-format
stream-json`），已按指南补：结果 `subtype` / `errors_info.category` 失败分类、`total_cost_usd`
记账、`--model` / `--max-turns` 可配、未登录输出识别。Python SDK（`codebuddy-agent-sdk`，
Preview）本机未安装；如后续需要 `canUseTool` 回调 / hooks / 多轮会话，可以作为另一个适配器接入，
但 SDK 默认不加载 `~/.codebuddy` 配置，需要显式 `setting_sources`。

**设置页（2026-12-20）**：Desktop `/settings/agents`（外部智能体）可配置 WorkBuddy
（CodeBuddy CLI）路径、模型、权限模式、最大轮次、超时、额外参数，带「测试连接」；
BFF 路由 `/api/settings/external-agents`（GET/PUT）和 `/api/settings/external-agents/test`（POST），
底层 CLI `external-agent show|save|test`。配置写 `.cortexia/external_agents.json`（已 gitignore），
不保存账号密码/token。其他平台在页底列出（Trae CN 标注暂不支持无头派发）。

**配置规范（2026-12-20）**：`cortexia_external_agent_spec.py` 定义 External Agent Spec v1，
文档 `docs/external-agent-spec.md`：`{"version":1,"agents":[...]}`，每个 agent 有
`id/name/adapter/enabled/command/model/permission_mode/max_turns/timeout_seconds/extra_args/env`；
适配器注册表含 `codebuddy_cli` / `trae_cli`；旧版平铺配置自动升级；CLI 增加
`external-agent spec|list|agent-add|agent-update|agent-remove`。

**暂不做**：自动登录/维持会话、绕过平台限制。多平台调度层已具备规范基础（加 adapter 即可扩展），
新平台仍按需逐个验证。

---

## 后续步骤（2026-12-20 定，待开工）

A3 已完成，B1、B2、B3 已完成。下面按顺序做，每步独立可验收；开工前先读本文件 A3 节和 `docs/external-agent-spec.md`。

### B1. 外部智能体 run 挂到会话工作台（2026-12-20 已完成）

**目标**：Cortexia 派给 WorkBuddy 的任务，在会话页顶部工作台显示为「监督中」卡片，
和本会话的内联任务并列；完成后卡片消失，结果回到会话。

**实现**
- `cortexia_external_agent.py`：`dispatch(..., session_id="")` 把发起会话写进 run 记录的
  `origin_session_id`（`session_id` 字段已被外部 CLI 自己的会话标识占用，不能复用）；
  新增 `active_runs(session_id=None, root=None)` 扫 `ext_*.json`，只返回 `running` 的
  run（顺手 `_reconcile`），每项带 `id/platform/task/status/started_at/last_step/session_id`；
  `runs` 子命令输出 JSON（`--session` / `--active`）。
- `plugins/external-agent/tools.py`：`ext_dispatch` 从 `ctx.session_id` 取会话 id 透传；
  schema 说明补「派发自动关联当前会话」。
- BFF：`desktop/src/app/api/external/runs/route.ts`（GET，`?session=` 过滤，调
  `external-agent runs --active`）；`cortexia.ts` 加 `getExternalRuns(sessionId, activeOnly)`。
- `session/page.tsx`：`externalRuns` state + 轮询（有任务时 3 秒，空闲 15 秒）；工作台卡片
  「监督 WorkBuddy：任务摘要 · run_id · 已运行 Ns · 最近工具」；run 出现时往会话里插一条
  「外部智能体任务进行中」消息（按 run_id 去重）。
- 结果回会话：`cortexia_api._finalize_chat` 在 `log_session` 时调
  `_report_finished_external_runs(session_id)`，把本会话派发、已结束且未报告过的 run
  以 `### assistant` 段落写进会话日志（状态/验收/结果摘要/写回链图），按
  `.cortexia/external_runs/reported_<session>.json` 去重。前端刷新后从日志恢复历史时
  就能看到结果报告。

**验收**：`tests/test_external_agent.py` 新增 `test_active_runs_and_session_filter`、
`test_cli_runs_subcommand`；`python tests/test_external_agent.py` 全过；
Desktop 构建通过（`/api/external/runs` 路由已生成）。

### B2. 外派判断与自动验收闭环（2026-12-20 已完成）

**目标**：模型知道什么时候该把任务交给外部智能体，派发后自动监督和验收。

**实现**
- `cortexia_api.py` 系统提示词（外部智能体段落）补「外派判断」规则：
  - 适合外派：自包含的编码/批量处理/长调研/生成文件类任务，预计超过 1-2 分钟，结果可验收；
  - 不外派：需要链图/记忆/画像/日程的问题、几分钟能答完的问答、有副作用需审批的操作
    （发消息、删文件、控制本机界面）；
  - 派发时：任务描述自包含（路径、目标、验收方式），`context` 放背景；先回复用户
    「已派给 WorkBuddy，进度看顶部工作台」，再调 `ext_dispatch`；同一平台并发不超过 2 个；
  - 用户明确说「让 WorkBuddy 做 X」时不要自己动手；普通问答不触发外派；问进度先调 ext_status。
- 自动验收：`cortexia_external_agent._maybe_auto_accept` 在 `_run_process` / `_run_sdk_process`
  成功结束后按配置调 `accept(run_id, mode="auto")`；配置 `.cortexia/external_agents.json`
  加 `auto_accept: true`（顶层，默认关闭），规范 `normalize_config` 保留该字段，
  `get_settings` 返回 `autoAccept`，`save_settings` 可写，设置页「外部智能体」有开关。
- 失败处理：`_external_run_report` 在验收 failed / needs_review 时补一句
  「可以重派，或让 Cortexia 自己做」/「可让 Cortexia 用 ext_accept 复核」；
  系统提示词要求验收失败时把 error / acceptance.reason 原文带回会话并给两个选项。

**验收**：`tests/test_external_agent.py` 新增 `test_auto_accept_on_finish`、
`test_auto_accept_setting_roundtrip`；全过。真实外派（「让 WorkBuddy 在 workspace/项目/demo
下写 hello.py 并跑通」）需重启 API 后在 Desktop 里实测。

### B3. 工作台细节打磨（2026-12-20 已完成）

- 工作台卡片支持「取消」：内联任务调 `POST /api/abort {task_id}`（只中止该任务，
  `cortexia_abort.abort_task` 按 question_id 记录，`run_tool_loop` / `WorkspaceToolContext`
  按 task_id 检查，同会话其它任务不受影响）；外部 run 调 `POST /api/external/cancel`
  （BFF 调 `external-agent cancel <run_id>`）。
- 内联任务阶段显示更细：`phase` 事件新增 `external`（派发/查进度/验收/取消外部智能体时
  由 `_execute_tool` 推），会话页 `PHASE_LABELS` 加「外部智能体」。
- 会话页头部加「问题 N」下拉列表，列出所有问题序号和摘要，点击跳到 `#q-<id>`。
- 多会话切换（A2）保留但不再作为主路径，不再往这个方向加功能。

**验收**：`tests/test_external_agent.py` 新增 `test_abort_task_is_per_task`、
`test_cli_cancel_subcommand`；全过。Desktop 构建通过（`/api/abort`、`/api/external/cancel`
路由已生成）。

### 开工前检查

- 改前端后重建：`cd desktop && CORTEXIA_NEXT_DIST_DIR=.next-desktop NODE_ENV=production npx next build`。
- 跑 `python tests/test_external_agent.py`、`python tests/test_subagent_parallel.py`、
  `python cortexia-ai.py plugin check`、`python cortexia-ai.py skill check`。
- 后端 `/chat/stream` 改动后重启 API 再测（旧进程不会加载新代码）。
- 测试用 `log_session: false`，避免污染 `project/_sessions/`。
