# 工具库规范与改造方案（Tool Runtime Spec v2）

状态：草案，待确认后进入 Phase 0。
日期：2026-12-25。
适用范围：Cortexia 工具层的全部工具：工作区 7 个 + 15 个插件的 223 个，共 230 个。

和现有文档的关系：

- `docs/tool-contract.md` 管工作区 7 个工具的参数、返回字段、沙箱和截断规则，已部分落地。本文不推翻它；它定义的 `ok` / `error` / `error_code` / `truncated` / `warnings` 语义继续有效，统一收进本文的 `_meta` 封套，Phase 3 收口。
- 本文定义所有工具共用的执行契约：怎么声明、怎么执行、怎么取消、怎么超时、怎么证明做成了、怎么回滚、怎么观测。
- 实现与本文冲突时以本文为准；要改契约先改本文。

---

## 0. 目标

改造完工具层要满足五条可验收的性质：

1. 不会静默挂死。每个工具都有可预期的耗时上限；超时、预算耗尽、布不通都变成结构化结果，不再无限占着线程。
2. 失败可解释。模型拿到稳定错误码、错误分类、是否可重试、下一步建议，而不是一句异常字符串。
3. 成功可验证。写操作和外部操作的 `ok=true` 必须附证据（回读、审计、DRC、diff）；验证没过就不算成功。
4. 随时可中止，改坏可回滚。Esc / 任务取消在 1 秒内生效；写操作有快照或撤销令牌。
5. 可观测、可回归。每次调用有 run_id、耗时、状态、证据摘要，落账本；有离线评测盯住成功率、P95 耗时、挂死时长、中止延迟。

---

## 1. 现状（代码事实）

### 1.1 工具规模与执行路径

- 工作区工具 7 个：`read_file`、`list_dir`、`glob_files`、`grep_search`、`apply_patch`、`write_file`、`execute_command`。
- 插件 15 个、工具 223 个：eda 113、localclaw 43、component-hub 27、schedule 6、external-agent 5、trigger 5、trip-research 5、watch 4、hardware 3、map-trip 3、devtools 2、memory-search 2、project 2、session-export 2、weather 1。
- 分发只有一个入口：`WorkspaceToolContext.execute_one`（`cortexia_workspace_tools.py:1193`）→ `WORKSPACE_TOOL_FUNCTIONS` 或 `_execute_plugin_tool` → `cortexia_plugins.execute_plugin_tool`（`cortexia_plugins.py:248`）→ `plugins/<name>/tools.py:execute(tool_name, args, ctx)`。
- 执行线程：`/chat/stream` 通过 `loop.run_in_executor(None, ...)`（`cortexia_api.py:2817`）把整个任务丢进默认线程池；工具在共享线程池里同步执行，和进程内其它任务共用 GIL。
- 事件：SSE 目前只有 `step` / `tool_start` / `tool_result` / `phase` / `llm` 五类，工具开始到返回之间没有任何中间状态。
- 权限：manifest 的 `risk`（readonly / normal / high）+ `ToolPermission` 五档模式，框架层统一判定。这个模型保留不动。
- 失败经验：`cortexia_experience.attach` 在 `execute_one` 末尾跑，只记录工具名、归一化错误文本、参数键，没有耗时、状态分类。设计见 `docs/experience-layer.md`。

### 1.2 缺口

| 缺口 | 现状（代码事实） | 后果 |
|------|------------------|------|
| 结果结构不统一 | 工作区工具有一部分 `ok` / `error_code`（error_code 共 11 处）；EDA、localclaw 用 `ok` / `error`；schedule、trigger 等直接返回业务 dict。`execute_one` 和 `_result_failed` 以 `"error" in result` 或 `ok is False` 判定成败 | 模型看不到状态、证据、耗时，只能猜成没成 |
| 没有框架级超时和预算 | `execute_command` 有 60s 默认 / 300s 上限并杀进程树；EDA `_run` 有 `timeout_ms`（默认 60s、上限 600s、0.2s 轮询中止）；`pcb_route` 的纯 Python 搜索没有任何上限 | 一个布不通的网络能把工具循环占住几十分钟 |
| 取消靠工具自觉 | `cortexia_abort` 有全局 Esc 和按 task 取消；`execute_one` 只在执行前查一次，A* 每 256 次 pop 查一次，EDA 子进程轮询查 | 不看标志的工具不可中止；用户按 Esc 可能没反应 |
| 没有进度 | SSE 只有 tool_start / tool_result；`/activity` 只报 active_jobs 数量 | 长操作期间只有“正在运行”四个字，用户和模型都不知道进行到哪 |
| 成功不等于做成 | EDA `_invoke` 的 `ok=true` 只代表 JS 跑完，操作成不成看 `value`；`pcb_route` 布不通也返回 `ok=true` + `failed_nets`；没有统一证据字段 | 模型按 ok 汇报完成，实际板子没布通 |
| 错误不可分类 | 多数工具只有一句中文或异常字符串；`error_code` 只覆盖工作区工具的一部分 | 模型分不清参数错、环境没起、能不能重试 |
| 没有幂等/回滚契约 | 只有 PCB 有 `pcb_incremental` 自动留底和 `pcb_rollback`；其它写操作没有；快照 id 没有统一暴露给模型 | 改坏了不知道回到哪 |
| 没有并发互斥 | 同一会话可并发 3 个任务，共享线程池；两个任务同时改同一块 PCB 或写同一文件没有锁，EDA 画布类接口只作用于激活文档 | 状态交错，后写的覆盖先写的 |
| 没有调用账本 | LLM 有 `.cortexia/llm_usage.jsonl`；工具只有 `experience/failures.jsonl` 的 ok/fail，没有耗时、run_id、参数摘要、证据 | 出问题只能靠 py-spy 现场抓栈 |
| 描述符信息不足 | `plugin.json` 每工具只有 name / description / input_schema / risk | tool_search、tool describe 拿不到耗时量级、是否长任务、是否可取消、有没有副作用 |

### 1.3 今天的样本事故（2026-12-25 00:22 起）

- 会话 `web_my16tue0_k60z`，用户消息「把那块stm32板子改好」。工具循环第 10 步调用 `pcb_route`，目标板 `STM32F103C8T6最小系统板`。前一步 00:21:51 `pcb_audit` 刚返回，00:21:58 LLM 给出第 10 步的工具调用，之后一直没返回。
- 后端进程 32340 的线程栈：`cortexia_pcb_router.py` → `route_board` → `_build_router` → `route_net` → `astar`，正在给网络 `5V` 做 A*（线宽 30mil，起点通孔焊盘 (1500,1400)，终点顶层贴片焊盘 (1428.9,1553.5)）。py-spy 局部变量显示 `pops=136740`，2 分半后 `146283`，约 65 个节点/秒。
- 网格 5mil，板框 2300×1700mil，两层状态空间约 31 万个节点。A* 没有节点上限，要把可达空间搜完才返回失败；搜到近一半仍没到终点，这个网络大概率布不通。
- 慢的主因：`via_blocked_by_existing` 对每个候选节点遍历全部既有走线和过孔算距离；每次 `is_blocked` 还要按线宽半径做 7×7 邻域查表。
- 整个过程没有任何进度事件，`/activity` 只有 active_jobs=1。板子没被改坏：`route_board` 在 `_build_router` 之前只做了 DRC 规则、禁布区、层设置这类前置动作，走线和过孔是搜索完成后才一次性 `_emit` 写回 EDA 的。
- 这是标准样本：缺预算、缺进度、缺快速判负、缺索引、缺证据。

---

## 2. 规范 v2

### 2.1 一次工具调用的生命周期

```
execute_one(tool, args)
  1. 权限判定（现有 ToolPermission，不动）
  2. run 开始：定 run_id、登记 active_runs、算 deadline_at（账本在结束时写一行 finished，见 2.9）
  3. preflight：工具自检前置条件（会话在、PCB 已激活、文件存在……），
     失败返回 PRECONDITION_FAILED / NOT_READY
  4. 资源锁：工具在拿到真实资源键后调 ctx.lock
  5. 执行：工具用 ctx；期间可 ctx.progress / ctx.check_abort / ctx.budget
  6. 撤销凭据：写/外部工具返回 undo token
  7. verify：按 manifest 的 verify 收集证据；不通过就降级 failed / partial
  8. normalize：旧返回补全成统一封套 _meta
  9. 账本追加一行 finished，摘除 active_runs
 10. experience.attach（改用 status / error_code / duration）
 11. 返回工具循环
```

控制类异常三个，由框架接住转成对应 status 和错误码：

- `ToolAborted`：继承 `cortexia_abort.Aborted`，兼容旧的 `except cortexia_abort.Aborted`
- `ToolTimeout`
- `ToolBudgetExceeded`

工具内部可以自己接住做清理，但清理完必须重新抛出或返回对应的失败封套。

### 2.2 工具描述符 manifest v2

`plugin.json` 每个工具在现有 `name` / `description` / `input_schema` / `risk` 之外增加可选元数据。字段缺失时按右列默认值推导，旧 manifest 不改也能跑。工作区工具没有 plugin.json，元数据写在 `cortexia_tool_runtime.py` 的 `WORKSPACE_TOOL_SPECS` 里，字段相同。

| 字段 | 取值 | 省略时默认 | 说明 |
|------|------|------------|------|
| `effect` | `read` / `write` / `external` | readonly→read，其余→write | 副作用性质。不参与权限，只用于验证、锁、账本 |
| `idempotent` | bool | read→true，其余 false | 相同参数重复调用是否等价 |
| `timeout_ms` | int | readonly 15000 / normal 120000 / high 300000 | 单次调用墙钟上限，框架强制 |
| `cancelable` | bool | true | 承诺响应 `ctx.check_abort()` |
| `progress` | bool | false | 执行期间会发 `tool_progress` |
| `long_running` | bool | false | 走 job 模式，见 2.12 |
| `resource` | str 或 null | null | 资源类型：`pcb` / `sch` / `eda_session` / `workspace_write` / `desktop` / `external` |
| `limits` | object | null | 预算上限，如 `{"nodes": 60000}`，工具用 `ctx.budget` 消耗 |
| `verify` | object 或 null | null | 见 2.10；write / external 必填 |
| `undo` | object 或 null | null | 见 2.11 |
| `cost_hint` | `fast` / `slow` / `minutes` | normal 按 risk 推 | 给模型和 tool_search 的耗时量级提示 |
| `isolation` | `thread` / `process` | `thread` | `process` 由进程池跑、超时 terminate（Phase 2 实现） |

### 2.3 执行上下文 ctx

`WorkspaceToolContext` 就是 ctx。v2 只加属性和方法，不删不改旧属性（`workspace`、`vault_dir`、`permission`、`session_id`、`task_id`、`cwd`、`allowed_tools`、`results`、`errors`）。

新增：

- `ctx.run_id`：本次调用 id，格式 `tr_<本地时间 YYYYMMDD_HHMMSS>_<4位随机>`
- `ctx.deadline_at`、`ctx.timeout_ms`、`ctx.remaining_ms()`：`deadline_at` 是 UNIX epoch 秒；`remaining_ms()` 到点或已过返回 0，没有活动 run 时返回 None（`deadline_at` 也是 None，`timeout_ms` 为 0）
- `ctx.check_abort()`：任务取消、全局 Esc、run 取消、deadline 到、预算耗尽任一成立就抛对应异常。工具在循环里每 ≤50ms 或每 N 次迭代调用一次
- `ctx.progress(phase, message="", current=None, total=None, force=False, **detail)`：phase 变化或首次上报立即发，其余按 500ms 节流；`force=True` 跳过节流；被节流时仍更新 active_runs 的 phase/current/message，推 SSE `tool_progress`；没有事件出口时是 no-op，绝不抛异常
- `ctx.budget(name, limit=None)`：返回计数器，`.tick(n=1)` 累计并在超限时抛 `ToolBudgetExceeded`，`.remaining()` / `.used()`。`limit` 默认取 manifest `limits[name]` 或 `config.tool_runtime.budgets[name]`
- `ctx.log(message)`：追加到 `.cortexia/tool_logs/<run_id>.log`，best-effort（只在有会话或显式账本时落盘）
- `ctx.lock(resource, mode="exclusive", timeout_s=5)`：上下文管理器，返回锁 token；拿不到抛 `ResourceBusy`（错误里带持有者 run_id / 工具名），映射为 BUSY
- `ctx.add_artifact(path_or_id, kind="file")`：登记产物到 `_meta.artifacts`
- 审批等待：`ctx.check_permission()` 包住 `permission.check`，等待人工审批期间暂停 deadline 计时，审批耗时不挤占工具超时

EDA 等插件工具不用自己造 ctx：它们在执行前由框架通过 contextvar 注入 task_id，v2 加上 run 级上下文，插件拿到的还是同一个对象。

### 2.4 统一结果封套

所有工具返回 dict。业务字段原样保留在顶层（现有模型、前端、测试都按顶层读）；框架元数据统一放保留键 `_meta`。不把 `status`、`evidence`、`summary` 提到顶层当保留字，是因为现有工具里这几个名字有业务用途（schedule 的日程 status、trigger 的状态 status、localclaw 的 evidence、subagent 的 summary），放顶层会撞名。

```json
{
  "ok": true,
  "error": "",
  "error_code": "",
  "业务字段": "...",
  "_meta": {
    "spec_version": 2,
    "run_id": "tr_20261225_004501_ab12",
    "status": "success",
    "duration_ms": 41870,
    "summary": "18 个网络全部布通，审计通过",
    "error": null,
    "evidence": [],
    "undo": {"available": true, "kind": "snapshot", "token": "s0014", "restore_tool": "pcb_rollback"},
    "artifacts": [],
    "warnings": [],
    "budget": {"used": {}, "limit": {}},
    "next_actions": []
  }
}
```

status 取值：

| status | 含义 | ok |
|--------|------|----|
| `success` | 执行完成且 verify 通过（read 工具无需 verify） | true |
| `partial` | 执行了、返回了有效业务字段，但没达全部目标（如 `failed_nets` 非空、审计有失败项） | false |
| `failed` | 没做成，error / error_code 非空 | false |
| `aborted` | 用户或任务取消 | false |
| `timeout` | 到 deadline | false |
| `budget_exceeded` | 预算耗尽 | false |
| `running` | 仅 job 模式：已受理，尚未完成 | true（仅表示受理成功） |

规则：

- `ok` 是业务可用性的总开关：只有 `success`（和 job 的 `running`）为 true。迁移 `pcb_route` 时把“返回了 failed_nets 但 ok=true”改成 `status=partial` + `ok=false`，`failed_nets` 字段保留。
- `_result_failed` 改为：`result.get("ok") is False` 或 `"error" in result` 或 `_meta.status` 不在 `("success", "running")`。`partial` 算未完成，交付闸门不认。
- 没有 `_meta` 的旧返回由 `normalize_result` 在 `execute_one` 出口补：`spec_version=1`、`status` 按旧字段推导、`duration_ms` 由框架计时、`evidence=[]`。补全后的副本进 `ctx.results` 和账本；返回给模型的顶层字段一个不动。

### 2.5 错误码

沿用 `docs/tool-contract.md` 已有错误码，补控制类、并发类、外部类、验证类。错误码是稳定字符串，模型据此分支；`_meta.error` 给分类和是否可重试。

| 类别 | 错误码 | 可重试 | 含义 / 处理建议 |
|------|--------|--------|-----------------|
| input | `INVALID_ARG` | 否 | 参数非法，改参数 |
| input | `NOT_FOUND` `EXISTS` `AMBIGUOUS` `TOO_LARGE` `BINARY` `OUT_OF_RANGE` `BAD_PATTERN` `ENCODING` | 否 | 同 tool-contract.md |
| input | `PRECONDITION_FAILED` | 否 | 前置条件不满足（先画板框、先开工程、先建板） |
| permission | `DENIED` | 否 | 权限拒绝或用户拒绝；不记失败经验 |
| control | `ABORTED` | 否 | 用户取消 |
| control | `TIMEOUT` | 看情况 | 先看已得结果，再决定是否缩小范围或加长时间 |
| control | `BUDGET_EXCEEDED` | 否 | 原参数再调一样超，必须换策略或缩小范围 |
| concurrency | `BUSY` | 是 | 资源被占用；错误里带持有者 run_id / 工具名 |
| concurrency | `CONFLICT` | 否 | 状态被外部改了，先重读再操作 |
| external | `EXTERNAL_UNAVAILABLE` | 是 | lceda 没起、本机服务连不上 |
| external | `SHELL_MISSING` | 否 | 找不到 shell / 可执行文件 |
| external | `EXTERNAL_ERROR` | 看情况 | 外部进程报错，detail 带原始输出 |
| external | `NOT_READY` | 是 | 文档没就绪、服务启动中，稍后重试 |
| quality | `PARTIAL` | 否 | 有产出但未完成，按 evidence / next_actions 继续 |
| quality | `VERIFY_FAILED` | 否 | 执行返回了，但验证没过 |
| internal | `INTERNAL` | 否 | 未归类异常，附 traceback 摘要进 run 日志 |

每个失败结果至少含：`ok=false`、`error_code`、`error`（中文建议句，带下一步）、`_meta.error = {"category", "retryable", "reason"}`。

### 2.6 超时、预算、心跳

- 单次调用 deadline 由 `manifest.timeout_ms` 决定，运行时可用 `config.tool_runtime.timeout_ms.<tool>` 覆盖；工具参数里的 `timeout_ms` 只能往小调，不能超过 manifest 上限。同步工具硬上限 600000ms，超过的必须走 job。
- 到点的执行：调用开始时算 `deadline_at`，watchdog 到点置 run 级取消标志。Python 线程杀不掉，执行力靠契约：所有可能超过 1 秒的循环必须周期性调 `ctx.check_abort()`（≤50ms 一次）；子进程类工具必须轮询并杀进程树。不满足的过不了 conformance 测试。确实无法协作的阻塞调用声明 `isolation: "process"`，由进程池跑、超时 terminate（Phase 2 实现）。
- 预算：工具在热循环里 `ctx.budget("nodes").tick()`。超限抛 `ToolBudgetExceeded` → `status=budget_exceeded`、`error_code=BUDGET_EXCEEDED`，保留已完成的部分业务字段和证据；`summary` 写清“在 X 上达到预算 N，剩余未做”。禁止裸抛异常。
- 心跳：预期超过 2 秒的工具必须 `progress=true`，执行期间至少每 2 秒产生一次进度事件（阶段切换立即发）。子进程等待期间由框架层循环自动发 `{phase:"waiting", message:"等待 lceda-pro …"}`，保证不会长时间静默。

### 2.7 取消

- 取消源：全局 Esc（`cortexia_abort`）、按任务取消（question_id）、按 run 取消（job_cancel）。`ctx.check_abort()` 合并检查这三个，加上 deadline 和预算。
- 响应要求：check_abort 调用点之间 ≤50ms；子进程轮询 ≤200ms；中止后 ≤1 秒返回 ABORTED；已经写入的副作用要有 undo token 或回滚到操作前；工具在 `except ToolAborted` 里清理，清不干净就不许吞掉异常。
- 中止不打失败经验（保持现有规则），账本记 `status=aborted`。

### 2.8 资源锁与并发

- 进程内锁表，按 resource key。写互斥、读写互斥、读读共享。锁带持有者 run_id、工具名、获取时间和 TTL。默认等 5 秒，拿不到返回 BUSY，错误里给持有者 run_id，模型可以等、可以提示用户。
- 资源键约定：

| 资源键 | 谁拿 | 说明 |
|--------|------|------|
| `pcb:<pcb_uuid>` | pcb_route / pcb_ca_place / pcb_place / pcb_move / pcb_clear_routing / pcb_rollback 等 PCB 写工具 | 同一块板同时只允许一个写 |
| `sch:<sch_uuid>` | sch_layout / sch_place_components / sch_* 写工具 | 同上 |
| `eda:session:<sid>` | eda_open / eda_close / 会话级操作 | 会话生命周期互斥 |
| `workspace:write` | write_file / apply_patch / 带写动作的 execute_command | 只读命令不拿锁 |
| `desktop:input` | localclaw 动作类工具 | 防止两个任务抢鼠标键盘 |
| `external:<agent_id>` | ext_dispatch | 同一外部 agent 不并发派发 |

- 真实 key 要先查激活文档或板子 uuid，所以锁由工具在前置检查之后调 `ctx.lock`，框架不猜参数。
- 同一会话并发 3 个任务之间同样受锁约束，这是“同一块板子被两个任务同时改”的兜底。

### 2.9 进度、事件与账本

- SSE 新增 `tool_progress`；`tool_start` / `tool_result` 增加 `run_id`、`status`、`duration_ms`、`summary`、`evidence_ok` 字段（旧前端忽略未知字段不坏）。

```json
{"type":"tool_progress","run_id":"tr_20261225_003001_ab12","tool":"pcb_route","task_id":"q_...",
 "phase":"route","message":"布线 5V (3/18)","current":3,"total":18,"pct":0.17,
 "detail":{"net":"5V","expanded":12000,"budget":60000},"ts":"2026-12-25T00:30:01+08:00"}
```

- 模型侧：同步工具执行期间模型是阻塞的，进度主要给用户、`/activity` 和账本；job 模式通过 `job_wait` 的返回值给模型看进度。
- `/activity` 增加 `active_runs`：`[{run_id, tool, session_id, task_id, started_at, phase, message, current, total}]`。桌面端、企微网关都能看。
- 账本 `.cortexia/tool_runs.jsonl`，一次调用一行：

```json
{"ts":"2026-12-25T00:22:02+08:00","run_id":"tr_20261225_002202_3f9a","session":"web_my16tue0_k60z",
 "task_id":"q_...","tool":"pcb_route","plugin":"eda","risk":"high","effect":"write",
 "args_digest":"sha1:...","args_keys":["session_id","net_widths","net_order"],
 "status":"partial","error_code":"PARTIAL","duration_ms":2643120,"progress_events":37,
 "evidence_ok":false,"undo_token":"s0014","resource":"pcb:45de11e2ce556ef2","aborted":false}
```

- 参数记录：保留 `args_digest` 和 `args_keys`，并记录脱敏截断后的 `args`（整体序列化 ≤ 2048 字符，单值 ≤ 300 字符，列表 ≤ 20 项，超长时只留 `_truncated` + `_keys` + `_digest` + 预览）；键名命中 `key|token|secret|password|cookie|auth` 的值一律替换为 `***`，任何情况下不进日志或账本。文件超 2MB 保留最近 2000 行（同经验层）。
- 查询：`python cortexia-ai.py tool runs [--limit 20] [--status partial] [--since ...]`；`tool invoke` 的输出包含 `_meta`。
- 运行日志：EDA、pcb 路由、localclaw 这类复杂工具把过程写到 `.cortexia/tool_logs/<run_id>.log`，失败时账本记路径。

### 2.10 验证与证据

- 规则：`effect` 是 `write` 或 `external` 的工具，manifest 必须声明 `verify`；没有证据的 ok 不允许是 `success`。read 工具 `verify` 可为 null。
- 过渡期边界：`tool check` 只对**声明了 v2 元数据**的 write/external 工具强制 verify；legacy 工具在 Phase 3 结束前清零（`tool check --strict` 把剩余 legacy 也判失败）。`risk=high` 且 `verify.kind="none"` 时必须在 `verify.reason` 写明豁免理由，否则 `tool check` 报 problem；非 high 的 `verify=none` 记 warning。
- 三种 verify 形式：
  - `self`：工具自己验证（内部回读、重新 snapshot），结果写进 `_meta.evidence`。
  - `tools`：框架在工具返回后按顺序跑验证工具，全部通过才算过。声明形如 `{"kind":"tools","tools":["pcb_audit","pcb_check_drc"],"require":["routing_complete","pad_short"]}`。
  - `none`：只允许 read 工具。write / external 声明 none 时框架把状态压成 `partial`，summary 写“未验证”。
- 证据结构：

```json
{"kind":"audit","source":"pcb_audit","ok":true,"summary":"routing_complete=true; pad_short=0",
 "data":{"routing_complete":true,"pad_short":{"ok":true}},"ts":"2026-12-25T00:31:10+08:00"}
```

- `_meta.evidence` 保留最近 5 条，单条 `data` 超 4KB 截断并附落盘路径。
- 验证失败：`ok=false`，`status` 按是否已有有效产出取 `failed` 或 `partial`，`error_code=VERIFY_FAILED` 或 `PARTIAL`；全部 evidence 保留，模型看得到是哪条没过。
- 证据直达交付闸门：`cortexia-ai.py` 的 `write_done` 判定改成“`status=success` 且 verify 通过”；hardware 流程的 `_audit_failure_from_tool` 优先读 `_meta.evidence` 的未通过项，不再只解析各工具自己的字段。

### 2.11 幂等、快照与回滚

- manifest.undo：`{"kind":"snapshot","provider":"cortexia_pcb_incremental","restore_tool":"pcb_rollback"}`。框架不实现具体快照，只负责统一暴露 token 和恢复工具；留底由插件自己做（PCB 现在的 `_pcb_autobackup` 已经是这个模式）。
- 新写工具在第一次写之前必须留底，或声明 `undo=none` 并在 summary 里说明不可回滚。`write_file` / `apply_patch` 不强制快照，但必须返回回读证据（大小、hash、changes）。
- 幂等工具遇到可重试错误（BUSY、EXTERNAL_UNAVAILABLE、NOT_READY）时，框架最多自动重试 1 次（间隔 1 秒，可被 Esc / deadline 打断，deadline 内剩余 <1.1s 不重试）；非幂等工具不自动重试，`retryable` 交给模型判断。Phase 4 已落地：`execute_one` 等待期间发 `retry` 进度，账本记 `retries`。
- 通用撤销工具 Phase 2 增加：`tool_undo(run_id | token)` 按 `undo.restore_tool` 分发；pcb 直接转 `pcb_rollback`。

### 2.12 长任务（job）

- 适用：单次可能超过 5 分钟，或需要跨多轮观察的任务（外部 agent 派发、整板布局、批量导出）。同步工具上限 10 分钟，超过的必须改 job。
- 流程：工具声明 `long_running=true`。调用后 preflight 通过立刻返回 `_meta.status="running"`、`_meta.job_id`；工作在后台线程或进程里跑，进度走同一套 `tool_progress`。框架提供通用工具 `job_wait(job_id, timeout_s=60)`（返回进度或最终结果封套）、`job_status(job_id)`、`job_cancel(job_id)`。每次 `job_wait` 调用算模型 1 步（避免模型拿它当无限轮询）。
- 任务取消（Esc / 取消按钮）自动传播到该 task 下所有 running 的 job。
- 重启恢复：job 状态存 `.cortexia/jobs/<job_id>.json`；后端重启后进程内找不到的 running job 标 interrupted，沿用 external_agent 现有规则。
- 现有 `ext_dispatch` / `ext_status` / `ext_accept` 工具名保留，Phase 2 内部改走 job 注册表。
- `pcb_route` 在 Phase 1 先做同步 + deadline（目标 P95 < 180 秒）；只有基准测试证明经常超过 3 分钟才升 job。

### 2.13 兼容与旧工具默认

- 旧工具一行不改也能跑：`execute_one` 出口 normalize，缺省元数据按 2.2 默认列推导，status 由现有返回推。现有测试必须全过。
- 已迁移 v2 的工具返回 `_meta.spec_version=2` 并遵守全部契约。
- 迁移状态由 `tool check` 统计：每个工具要么 v2，要么显式 legacy（只降不升，Phase 3 结束清零）。
- `docs/tool-contract.md` 定的字段（truncated / warnings / changes 等）继续留在顶层；`_meta` 只做加法。两者冲突时以旧字段的类型和语义为准。

### 2.14 不变的东西

- 权限模型（risk + 五档模式 + 审批弹窗）不变；`effect` / `long_running` 不参与权限判定。
- 插件安全边界不变：插件是可信代码，不做运行时沙箱。
- 工作区沙箱、只读内核、`cortexia_spill` 落盘、Esc 作用域规则、经验层的拒记录/中止不记录规则都不变。

---

## 3. 闭环质量在工具循环里的落点

| 位置 | 现状 | 改法 |
|------|------|------|
| `_tool_result_text`（`cortexia-ai.py:1312`） | `json.dumps` 整个 dict | 不变，`_meta` 一起给模型；系统提示加一段状态词汇：success 可交付，partial 有产出但未完成必须继续或说明，failed / timeout / budget 先看 error_code 和 next_actions，不要原样重试 |
| `_result_failed`（`cortexia-ai.py:2289`） | 看 `error` / `ok` | 增加 `_meta.status`；partial 算未完成，计入失败连击 |
| 交付闸门（`run_tool_loop` 的 `write_done` / `hardware_flow`） | 只要 `write_file` / `apply_patch` 返回无 error 就算写过 | `write_done` 需要 `status=success` 且有 ok 证据；只有写入没有验证结果时继续催验证 |
| `_audit_failure_from_tool`（`cortexia-ai.py:1187`） | 解析具体工具字段 | 优先读 `_meta.evidence` 的未通过项 |
| 经验层（`cortexia_experience`） | 失败签名以归一化错误文本为主 | 签名并入 `error_code` 和 status；timeout / budget 单独归类；aborted / denied 仍不记失败 |
| 最终回答后检查 | 未完成实际修改标记 | 新增：本轮有工具 `status=partial` 或未验证，而模型声称“已完成 / 改好了”时追加未完成提示 |
| 模型侧 prompt | 工具只有 description | tool_search 和 tool list 返回 effect / long_running / cost_hint；耗时长的工具描述带时间量级 |

---

## 4. 改造方案（分阶段）

### Phase 0：运行时骨架 + 兼容适配（2-3 天）—— 已完成（2026-12-25）

已落地：`cortexia_tool_runtime.py`（异常 / `ok_result` / `fail_result` / `partial_result` / `normalize_result` / `RunRegistry` + watchdog / `ResourceLocks` / `RunLedger` 含脱敏参数 / `Budgets` + `BudgetCounter` / `runtime_config` / `WORKSPACE_TOOL_SPECS` / `check_tool_runtime`）；`WorkspaceToolContext` 的 v2 方法与 run 生命周期、审批暂停 deadline、控制异常映射；`PluginTool` v2 元数据与校验、`plugin_tool_schemas` 附带 meta；API 的 `on_progress=emit`、`/activity.active_runs`、`/abort` 联动；`_result_failed` / 交付闸门 / `_audit_failure_from_tool` 读 `_meta`；系统提示状态词汇；CLI `tool runs` / `tool check`；`tool_api` 元数据与 `_meta`；前端 `tool_progress` 渲染；`tests/test_tool_runtime.py` 30 项。

本阶段未做（按原计划留给后续，其中通用撤销已在 Phase 2、`health-check` 接入 `tool check` 与可重试错误自动重试 1 次已在 Phase 4 完成）：verify 自动执行（`tools` 形式）、`isolation: "process"`、`ctx.lock` 的 TTL 自动过期、经验层签名并入 error_code/status。

新增 `cortexia_tool_runtime.py`：

- `ToolAborted`（继承 `cortexia_abort.Aborted`）、`ToolTimeout`、`ToolBudgetExceeded`、`ResourceBusy`
- `ToolResult` 构造助手：`ok_result(data, summary=..., evidence=..., undo=...)`、`fail_result(code, message, hint=..., detail=...)`、`partial_result(...)`
- `normalize_result(result, *, duration_ms, run_id, spec)`：旧格式补全 `_meta`
- `RunRegistry`：active_runs 登记、`/activity` 读取、run 级取消标志
- `ResourceLocks`：读写锁表、等待超时、holder 信息
- `RunLedger`：`.cortexia/tool_runs.jsonl` 追加、轮转、参数脱敏、digest
- `Deadline`：`deadline_at`、`remaining_ms`、watchdog
- 错误码表与分类表常量

改动文件：

| 文件 | 改动 |
|------|------|
| `cortexia_workspace_tools.py` | `WorkspaceToolContext` 加 v2 属性与方法；`execute_one` 接上 run 开始/结束、deadline、normalize、账本、经验层；`_execute_plugin_tool` 沿用 |
| `cortexia_plugins.py` | `PluginTool` 加元数据字段；`_validate_tool` 校验新字段；`plugin_tools` 输出带元数据；`execute_plugin_tool` 不吞错误分类 |
| `cortexia_api.py` | 建 ctx 时注入 `on_progress=emit`；`/activity` 加 active_runs；`_execute_tool` 透传 |
| `cortexia-ai.py` | `_result_failed`、交付闸门、`_audit_failure_from_tool` 读 `_meta`；系统提示加状态词汇 |
| `cortexia_tool_api.py` | `tool list` / `tool describe` / `tool invoke` 暴露元数据和 `_meta` |
| `cortexia-ai.py`（CLI） | 新增 `tool runs`、`tool check` 子命令 |
| `desktop/src/lib/chat-stream.ts` | 处理 `tool_progress` 事件（Phase 0 可以只写进步骤行，不改布局） |
| `tests/test_tool_runtime.py`（新增） | 见下 |

测试：

- 旧结果 normalize 各种形态：`{"error": ...}`、`{"ok": true, ...}`、无 ok 业务 dict、aborted、denied
- status 判定与 `_result_failed` 一致性
- 错误分类表全覆盖
- 资源锁：写写互斥、读写互斥、读读共享、超时 BUSY 带 holder
- 进度节流、`tool_progress` 事件、active_runs 更新
- deadline 超时（合成慢工具 ≤ 设定时间 + 1 秒返回）、取消（≤ 1 秒返回 ABORTED）
- 账本字段完整、敏感键脱敏、超过 2MB 轮转
- 现有 `tests/test_plugins.py`、`tests/test_workspace_tools.py` 等全部不改一行通过

验收：不改任何现有工具，框架层能对旧工具输出统一封套；合成慢工具能复现今天的事故并正确超时、中止、发进度。

### Phase 1：`pcb_route` 试点（3-5 天）—— 已完成（2026-12-25）

目标：同一块 STM32 板子重放，从 25 分钟黑盒变成有进度、有预算、秒级判负、可验证、可回滚的调用。

已落地：
- **搜索引擎**（`cortexia_pcb_router.py`）：`exact/block/occ/vocc` 改成整数网络 id 的平坦 `array('i')`；每个网络按实际线宽懒构建 padded bytearray 位图（两层阻塞图 + 可打孔图），A* 内 O(1) 查表，带 octile 启发和堆 tie-break；`via_blocked_by_existing` 的全量线性扫描和 `is_blocked` 的 7×7 邻域循环都删掉了，既有走线/过孔间距在建可打孔位图时一次性烘焙进去（不需要 100mil 分桶）。线性迁移/标记阶段和位图构建每 32 行都会 `_abort_check()`。
- **预算与 deadline**：`node_budget`（单边默认 40000）、`net_budget`（单网络默认 120000），可用 `opts` 或 `config.tool_runtime.pcb_route.node_budget/net_budget` 覆盖；`deadline_at`（epoch 秒，内部换算 monotonic）；每 64 次 pop 检查取消、deadline、net 预算；返回 `(path|None, reason=ok|unroutable|budget|deadline, pops)`。`route_net` 返回 `(ok, routes, info)`（含 `expanded/reason/failures/edges_remaining`）；`route_board` 新增 `failures: [{net, reason, expanded, edges_remaining}]`，`failed_nets` 和 stats 旧字段保持；二次“小线宽重试”只在 `unroutable` 时做，`budget/deadline` 不重试避免翻倍耗时。
- **进度**：`route_board`/`_build_router` 接收 `progress(ev)` 回调；每网络开始/结束（含重试）`force` 必发，长搜索每 1 秒或 5000 pop 发 `{net, net_index, net_total, expanded, budget}`。
- **插件层**（`plugins/eda/plugin.json` + `plugins/eda/tools.py`）：`pcb_route` manifest 补 v2 元数据（effect write / idempotent false / timeout 180s / cancelable / progress / resource pcb / limits / verify tools / undo snapshot / cost_hint minutes），输入增加 `verify / node_budget / net_budget`。前置检查后用 `ctx.lock("pcb:<uuid>")` 独占锁；透传 `deadline_at` 和包装后的 `ctx.progress`；返回带 `_meta.spec_version=2`。`failed_nets` 非空 → `status=partial, error_code=PARTIAL` + `next_actions`；默认布线后直接跑 `pcb.audit_board` 和 `pcb._drc_summary` 作为 evidence（`verify=false` 跳过并警告；与主操作共享 deadline，剩余 ≤500ms 跳过；审计 required `routing_complete/pad_short` 或 DRC 不过 → `partial/VERIFY_FAILED`；验证不可用 → `partial/PARTIAL` 不假装成功）。`_meta.undo` 用 `_pcb_autobackup` 快照 id，`restore_tool=pcb_rollback`；`backup` 顶层字段保留。
- **基准** `eval/pcb_route_bench.py`（离线读 `.cortexia/pcb_incremental/state_*.json` baseline，不连 EDA）：记录每网络 expanded/耗时和整板 P50/P95；报告写 `eval/pcb_route_report.json`。默认 keep-existing 模式：整板约 9.9s，吞吐约 3.6 万 pop/s，失败网络最大判负约 1.0s；`--clear-existing` 模式约 20.1s、约 5.0 万 pop/s、判负 0.61s；5V 在 0.6~0.9s 内以 `reason=budget` 判负并继续下一网络。
- **测试**：新增 `tests/test_pcb_router_budget.py`（10 项：节点/网络预算、deadline、取消、进度事件、与 HEAD 旧布线器抽样等价、既有异网走线/过孔间距回放、插件成功/partial/VERIFY_FAILED/verify=false/审计不可用）。现有 `test_pcb_review.py` 36 项、`test_pcb_incremental.py` 10 项、`test_pcb_render.py` 4 项、`test_eda_tools.py` 21 项、`test_tool_runtime.py` 30 项全部通过。

未做（留给 Phase 2）：verify 自动执行仍由 `pcb_route` 插件内自行调用而不是框架统一跑 `verify.tools`；`pcb_route` 的实际 EDA 端到端重放（需本机打开 EDA）与真实板子回滚验收未在离线基准里覆盖；`tool check` 仍只有 `pcb_route` 一个 v2 工具。

### Phase 2：EDA 工具族 + job + 通用撤销（已完成，2026-12-25）

- `plugins/eda/tools.py` 统一出口包一层 v2：`_run` 错误映射（exe 缺失 / 连接失败 → EXTERNAL_UNAVAILABLE，超时 → TIMEOUT，非 JSON 输出 → EXTERNAL_ERROR，文档未就绪 → NOT_READY 可重试）；等待期间每 2 秒发 waiting 进度。
- `eda_invoke`：显式区分“JS 跑完”和“业务成功”；`value.ok=false` → failed / partial；无法判定的标 `partial`（未验证）。
- 写类工具接资源锁（`pcb:<uuid>`、`sch:<uuid>`、`eda:session:<sid>`）；layout / route / 批量写统一 progress 与 deadline；导出类验证产物文件存在且非空。
- job 框架与 `job_wait` / `job_status` / `job_cancel`；external-agent 迁到 job 注册表，保留 `ext_*` 工具名。
- `tool_undo` 通用撤销，`pcb_rollback` 作为别名。
- 验收：113 个 EDA 工具清单全部带元数据；37 个 high 风险工具逐个补 verify；至少 `pcb_route`、`sch_layout`、`pcb_ca_place`、导出、DRC 走通进度 / 取消 / 证据。

落地（2026-12-25）：
- 元数据：`plugins/eda/plugin.json` 113 个工具全部 v2（29 read / 82 write / 2 external），37 个 high 工具逐个有 verify，13 个带 `_pcb_autobackup` 的 PCB 写工具声明 undo snapshot；`tool check` 报 v2=122（EDA 113 + external 5 + jobs 3 + tool_undo 1）、legacy=112、problems/warnings 0。
- `plugins/eda/tools.py` v2 包装层：`_run` 错误码映射 + 每 2 秒 waiting 进度 + `ctx.check_abort()`/deadline；写类工具预锁 session 粒度、`_ensure_*_active` 激活后补 `pcb:<uuid>` / `sch:<uuid>`；统一 `_meta`。`eda_invoke` 三态（value.ok true/false/未知）；导出校验产物存在非空；`sch_layout` check → audit evidence；`pcb_ca_place` geometry/preview evidence；audit/DRC 证据。
- 取消/进度：`cortexia_sch_layout.tool_scope` 钩子（`_invoke` 轮询取消/deadline + waiting 进度，layout/apply/verify 阶段）；`cortexia_pcb_router.ca_place` 接 `progress` / `deadline_at`。
- job：`cortexia_jobs.py` + `plugins/jobs/`（`job_wait` / `job_status` / `job_cancel`）+ `plugins/external-agent` 迁入（`ext_dispatch` 登记 job，job_id=run_id；`ext_cancel` 走 job；`/abort` 传播到 task 下 running job；重启 lost running → interrupted）。本地 job 支持在线程跑 callable、进度落盘、超时、取消、Esc watcher。
- 撤销：`plugins/tool-undo/` 的 `tool_undo(run_id|token)` 按账本 `restore_tool` 分发（PCB → `pcb_rollback(to=token)`，`pcb_rollback` 保留别名）；账本补 `restore_tool` / `undo_kind`。
- 测试：`tests/test_tool_runtime_jobs.py` 13 项；现有 EDA / PCB / sch_layout / external_agent / tool_runtime / plugins / loop 测试全部回归通过。

未做（留给 Phase 3/4 或真机）：verify 框架统一自动执行（`pcb_route` 仍是插件内自行跑 audit+DRC）；真实 EDA 上 Phase 2 进度/取消/导出/撤销的端到端重放（离线单测 + 桩覆盖）；`ext_accept` 还没改成 job 内建验收；其余插件（localclaw、component-hub、schedule 等）仍是 legacy。

### Phase 3：工作区工具 + 其余插件（已完成，2026-12-25）

- 工作区 7 工具补 `_meta` 与 verify：`write_file` / `apply_patch` 返回回读证据（hash、字节数、行数、changes）；`execute_command` 返回 process 证据（exit_code、duration、是否杀过进程树），超时记 TIMEOUT，带写动作的命令拿 `workspace:write` 锁；spill 路径进 artifacts。
- `docs/tool-contract.md` 状态更新为“已并入 v2 封套”，字段对照写进附录 C。
- localclaw 动作类补 self verify（`claw_verify` / `claw_observe`）；schedule / watch / trigger / hardware / weather 等轻量插件补元数据和错误码；component-hub 等外部服务工具补 EXTERNAL_UNAVAILABLE / BUSY 和超时。
- legacy 清零；`tool check` 把 legacy 数量作为失败项。

落地（2026-12-25）：
- `WORKSPACE_TOOL_SPECS` 7 个工具加 `v2_declared` / verify；`write_file` 写后回读（sha256 / bytes / expected_bytes / lines / op / content_lines），`apply_patch` 旧参数和补丁语言都按最终落盘状态回读校验（同文件多 hunk 只校验最终内容），`execute_command` 返回 process 证据并轮询 Esc / deadline，超时或中止杀进程树并记录 `killed` / `killed_tree`；写类命令拿 `workspace:write` 锁，只读命令不拿。
- `normalize_result` 对声明 v2 元数据的工具统一输出 `_meta.spec_version=2`；无 `error_code` 的失败按 `infer_error_code` 保守推断（控制类 / 并发 / 外部 / 权限 / 输入），框架自身格式错误仍为 `INTERNAL`；结果超长落盘时 `_meta.artifacts` 记录 spill 路径。
- 其余 13 个插件 105 个工具全部补齐 v2 元数据（effect / idempotent / timeout / progress / verify / resource / cost_hint）；localclaw 动作结果带 self verify 证据与截图 artifact，`expect` 未验证到会标 `partial/VERIFY_FAILED`；component-hub 写工具拿 `component-hub:write` 锁，服务不可达 / 超时 / 忙分别映射 `EXTERNAL_UNAVAILABLE` / `TIMEOUT` / `BUSY`，导出校验文件非空；hardware `hw_command` 带回读证据。
- `tool check` 把 legacy 数量作为失败项（`strict` 额外把 warnings 判失败）；当前 `tool check --strict` 报 v2=234、legacy=0、problems/warnings 0。
- 测试：新增 `tests/test_tool_runtime_workspace_plugins.py` 9 项；`test_tool_runtime.py` 的假工具 v2 计数与 spec_version 断言更新为 migrated 语义；workspace / plugins / EDA / PCB / sch_layout / external_agent / schedule / watch / triggers / weather / tool_api / loop 等回归全部通过。

### Phase 4：闭环回归与门禁（已完成，2026-12-25）

- `eval/tool_cases.py`：8 个离线固定用例（pcb 路由 fixture 成功 / 预算耗尽 partial、写入 + 回读验证、命令超时杀进程树、Esc / task 中止、job 取消、外部服务不可达、并发锁冲突），不依赖真实 EDA / 桌面 / 网络，临时目录 + 桩运行。
- `eval/tool_report.json` 指标：case 通过率、成功率、partial 率、P50 / P95 耗时、最长无进度时间、中止延迟、job 取消延迟、verify 覆盖率、自动重试次数、账本完整率；默认与已有报告对比输出 baseline delta（`--no-baseline` 跳过，`--baseline` 指定其他基线）。用例不符时退出码 1。

落地（2026-12-25）：
- `eval/tool_cases.py` 跑 8/8：成功率 0.25、partial 率 0.125、账本完整率 1.0、verify 覆盖率 142/142（写/外部工具全部有 verify），自动重试 1 次（component-hub 不可达幂等只读工具触发一次）。中止延迟约 0.6s（task 标志 → execute_command 轮询 → 杀树返回）。
- `execute_one` 对声明 `idempotent=true` 的工具在 `BUSY` / `EXTERNAL_UNAVAILABLE` / `NOT_READY`（且 deadline 还剩 >1.1s）时自动重试 1 次：等待 1 秒可被 Esc / 超时打断，发 `retry` 阶段进度，`active_runs.retries` 计数并写入账本 `retries` 字段；非幂等工具不自动重试。`write_file` / `execute_command` / component-hub 写锁的锁等待受 `ctx.remaining_ms()` 约束，避免锁等待撞穿 deadline。
- `tool check [--strict]` 保持 manifest 校验、legacy 统计、写/外部工具无 verify 判失败、warnings（strict）判失败；`health-check` 末尾输出 `[工具校验]` 摘要（v2/total、legacy、problems、warnings；不通过时列前 10 条）。
- 测试：新增 `tests/test_tool_runtime_eval.py`（eval 退出码/报告指标/基线 delta、health-check 接入）；`tests/test_tool_runtime.py` 等回归见附录 D。

### 排期

| 阶段 | 内容 | 人日 | 依赖 |
|------|------|------|------|
| Phase 0 | 运行时骨架 + 兼容适配 | 2-3 | 无（2026-12-25 已完成，见 4 节） |
| Phase 1 | pcb_route 试点 + 基准 | 3-5 | Phase 0（2026-12-25 已完成） |
| Phase 2 | EDA 工具族 + job + 撤销 | 5-7 | Phase 1（2026-12-25 已完成） |
| Phase 3 | 工作区工具 + 其余插件 | 5-7 | Phase 0（2026-12-25 已完成） |
| Phase 4 | 回归评测与门禁 | 3 | Phase 1 后并行（2026-12-25 已完成） |

总计 18-25 人日。硬顺序：0 → 1 → 2；3 在 0 之后可并行。

---

## 5. 风险与开放问题

- GIL：同步工具在线程池跑，纯 Python 重循环会拖慢 API 响应。Phase 1 用位图 + 预算把单次搜索压到秒级；如果基准压不下来，`pcb_route` 直接改走进程池隔离，不和 API 抢 GIL。不提前做。
- 兼容面：230 个工具只靠 normalize 兜不住语义，策略是先保旧工具不动，只改框架和试点，Phase 2/3 分批补元数据，测试兜底。
- 证据开销：verify 会多跑一次审计（`pcb_audit` 一次十几秒）。verify 和主操作共享 deadline，超时就 `status=partial`（已执行未验证），模型可单独再验。
- 锁粒度：同一工程的原理图和 PCB 先各自锁，遇到跨文档操作再合并成工程锁。
- EDA 桥本身不可靠（headless 文档层就绪不了、画布接口只认激活文档）是既有问题；本规范只负责把失败明确化、不假装成功，不替 EDA 修桥。
- `isolation: "process"` 需要序列化 ctx 和回调，Phase 0 只留字段，不实现。
- 开放问题（2026-12-25 已拍板，均以更稳定更强大为准）：
  1. `job_wait` 算 1 步模型步数（Phase 2 实现 job 工具时生效）。
  2. 账本记录脱敏截断后的参数（≤2048 字符，敏感键 `***`，长值/长列表裁剪），同时保留 digest 和键名，见 2.9。
  3. verify 对 `write` / `external` 工具强制；声明 v2 元数据的 `risk=high` 工具用 `verify.kind="none"` 时必须写 `reason` 豁免理由，由 `tool check` 校验；legacy 工具迁移期内只统计不拦截，`--strict` 全部拦截（见 2.10 过渡期边界）。

---

## 附录

### A. `pcb_route` manifest v2 示例

```json
{
  "name": "pcb_route",
  "description": "...",
  "input_schema": {"type": "object", "properties": {}, "required": ["session_id"]},
  "risk": "high",
  "effect": "write",
  "idempotent": false,
  "timeout_ms": 180000,
  "cancelable": true,
  "progress": true,
  "long_running": false,
  "resource": "pcb",
  "limits": {"nodes": 60000},
  "cost_hint": "minutes",
  "verify": {"kind": "tools", "tools": ["pcb_audit", "pcb_check_drc"], "require": ["routing_complete", "pad_short"]},
  "undo": {"kind": "snapshot", "provider": "cortexia_pcb_incremental", "restore_tool": "pcb_rollback"}
}
```

### B. 结果样例

成功（带证据和撤销）：

```json
{
  "ok": true,
  "nets": 18, "segments": 612, "vias": 140, "failed_nets": [], "failures": [],
  "_meta": {
    "spec_version": 2, "run_id": "tr_20261225_004501_ab12",
    "status": "success", "duration_ms": 41870,
    "summary": "18 个网络全部布通，审计通过",
    "error": null,
    "evidence": [
      {"kind": "audit", "source": "pcb_audit", "ok": true, "summary": "routing_complete=true; pad_short=0"},
      {"kind": "audit", "source": "pcb_check_drc", "ok": true, "summary": "0 violations"}
    ],
    "undo": {"available": true, "kind": "snapshot", "token": "s0014", "restore_tool": "pcb_rollback"},
    "budget": {"used": {"nodes": 132400}, "limit": {"nodes": 500000}},
    "warnings": [], "artifacts": [], "next_actions": []
  }
}
```

部分完成：

```json
{
  "ok": false,
  "failed_nets": ["5V"],
  "failures": [{"net": "5V", "reason": "budget", "expanded": 60000, "edges_remaining": 1}],
  "_meta": {
    "spec_version": 2, "run_id": "tr_20261225_003001_ab12",
    "status": "partial", "duration_ms": 74320,
    "summary": "17/18 个网络布通；5V 在节点预算 60000 内未找到路径，剩余 1 段",
    "error": {"category": "quality", "retryable": false, "reason": "5V 宽线不可达"},
    "evidence": [{"kind": "audit", "source": "pcb_audit", "ok": false, "summary": "routing_complete=false"}],
    "undo": {"available": true, "kind": "snapshot", "token": "s0014", "restore_tool": "pcb_rollback"},
    "next_actions": ["把 5V 线宽降到 20mil 或改四层后重布 5V", "检查 5V 焊盘周边的禁布区"]
  }
}
```

超时 / 取消：

```json
{"ok": false, "error": "pcb_route 超过 180000ms 已中止。请缩小网络范围或提高 deadline。", "error_code": "TIMEOUT",
 "_meta": {"spec_version": 2, "run_id": "tr_...", "status": "timeout", "duration_ms": 180012,
           "error": {"category": "control", "retryable": true, "reason": "deadline"},
           "undo": {"available": true, "kind": "snapshot", "token": "s0014", "restore_tool": "pcb_rollback"}}}
```

### C. 事件与账本字段速查

SSE `tool_progress`：`type, run_id, tool, task_id, phase, message, current, total, pct, detail, ts`。

SSE `tool_progress` 另带 `session_id`；`tool_start` 在调用前发出，此时 run 尚未创建，不带 `run_id`（run_id 从 `tool_progress` / `tool_result` 与账本取）。

SSE `tool_result` 增加：`run_id, status, duration_ms, summary, evidence_ok`；`ok` 改为 `not _result_failed(status)`（partial / timeout / budget_exceeded 记 false）。

账本一行：`ts, run_id, session, task_id, tool, plugin, risk, effect, args_digest, args_keys, args, status, error_code, duration_ms, progress_events, evidence_ok, undo_token, restore_tool, undo_kind, resource, aborted, timeout_ms`；`args` 是脱敏截断后的参数预览（见 2.9）。

`/activity` 增加：`active_runs: [{run_id, tool, session_id, task_id, started_at, phase, message, current, total}]`。

### D. 改动文件清单（汇总）

- 新增：`cortexia_tool_runtime.py`、`tests/test_tool_runtime.py`、`tests/test_pcb_router_budget.py`、`eval/pcb_route_bench.py`（Phase 0/1 已完成）；`cortexia_jobs.py`、`plugins/jobs/*`、`plugins/tool-undo/*`、`tests/test_tool_runtime_jobs.py`（Phase 2 已完成）；`tests/test_tool_runtime_workspace_plugins.py`（Phase 3 已完成）；`eval/tool_cases.py`、`eval/tool_report.json`、`tests/test_tool_runtime_eval.py`（Phase 4 已完成）；`cortexia_task_runtime.py`、`plugins/task-runtime/*`、`tests/test_task_runtime.py`、`eval/long_task_cases.py`、`eval/long_task_report.json`（长程任务运行时已完成）
- 改动：`cortexia_workspace_tools.py`、`cortexia_plugins.py`、`cortexia_api.py`、`cortexia-ai.py`、`cortexia_tool_api.py`、`cortexia_abort.py`（run 级取消钩子）、`cortexia_experience.py`（error_code / status 进签名）、`cortexia_pcb_router.py`、`cortexia_sch_layout.py`（Phase 2 取消/进度钩子）、`plugins/eda/tools.py`、`plugins/eda/plugin.json`、`plugins/external-agent/*`（Phase 2 迁 job）、其余 13 个 `plugins/*/plugin.json` 与 `localclaw` / `component-hub` / `hardware` 的 `tools.py`（Phase 3）、`desktop/src/lib/chat-stream.ts`（`tool_progress` / `task_state`）、`desktop/src/app/session/page.tsx`（任务状态）、`docs/tool-contract.md`（状态与字段对照）、`cortexia_health.py`（Phase 4 接入 tool check）、`cortexia_tool_runtime.py`（Phase 4 auto retry 常量/run.retries）
- 文档：本文；`CLAUDE.md` 在 Phase 0 落地后补一段指针；长程任务运行时见 `docs/long-horizon-task-plan.md`
