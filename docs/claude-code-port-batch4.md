# Claude Code 源码移植 第四批 · 设计

来源：`第三方参考项目/ClaudeCode泄露源码/`
两件事：
- A. 协调骨架（in-process swarm）
- B. 上下文压缩

只出设计，不动代码。评审通过后再按本文件落地，落地完把结论并进 CLAUDE.md。

前置事实（先对齐现状，避免设计飘在空中）：

- 现有 `cortexia_subagent.py`：一次性子代理，`run_subagent` / `run_subagents_parallel`，跑完返回结果，无持久、无邮箱。
- 现有 `cortexia_task_runtime.py`：单任务长程运行时，里程碑/验收/检查点。owner 只有一个，不是多工人共享的任务板。
- 现有 `cortexia_jobs.py`：本地线程 job，一次性 run + 进度/取消/超时。
- 现有 `cortexia-ai.py run_tool_loop`：工具循环。`_clear_old_tool_results`（第一批 microCompact）、`_compact_tool_messages`（字符预算 120k，把中段折成一条 LLM 摘要）。
- 现有 `cortexia_session_memory.py`：会话中途结构化笔记（四节），`context()` 只用于注入记忆块，没有参与压缩。

结论先行：A 是全新模块，B 是在现有压缩函数上升级。两者都不改只读内核。

---

# A. 协调骨架（in-process swarm）

## A.1 只学骨架，不学全部

Claude Code 的蜂群有一堆我们不需要的东西：tmux/iTerm2 pane 后端、跨机 `bridge:` 会话、UDS socket、跨进程文件锁。这些统统砍掉。

只保留四块骨架，正是它真正巧的地方：

1. 共享任务板（文件落盘，owner/status/blocked_by，claim 原子抢占）
2. 文件邮箱（每代理一个 inbox JSON，轮询收消息）
3. 常驻 worker 循环（跑完变 idle，等下一条消息或退出；空闲时顺便抢任务）
4. SendMessage（代理间点名/广播）

因为只在**同一进程**里跑，"跨进程一致"退化成"进程内 threading.Lock"，实现简单一个数量级。这是本设计和 CC 最大的分野，也是它对我们成立的原因。

## A.2 模块划分

新增三个模块 + 一个插件：

```
cortexia_swarm.py          # 任务板 + 邮箱 + worker 注册表（纯存储 + 协调原语）
cortexia_swarm_worker.py   # 常驻 worker 循环（线程）
plugins/swarm/             # 对外工具（模型在工具循环里调）
  plugin.json
  tools.py
```

不塞进 `cortexia_task_runtime.py`：那个模块的"任务"是单个长程目标，有自己的里程碑语义；swarm 的任务板是"一堆可并行的小活 + 抢占"，两者混在一起会把 task_runtime 的验收闸门搅乱。分开，互不依赖。

## A.3 数据落盘

根目录沿用工作区数据目录，放 `.cortexia/swarm/`：

```
.cortexia/swarm/<board_id>/
├── board.json                 # {name, created_at, lead, members:[name...], cwd}
├── tasks/<task_id>.json       # 每张任务卡
└── inboxes/<agent_name>.json  # 每个代理一个收件箱（JSON 数组）
worker 注册表（进程内存 + 落盘镜像）:
.cortexia/swarm/<board_id>/workers.json
```

任务卡：

```json
{
  "id": "t_20261228_ab12",
  "subject": "调研 auth 模块空指针",
  "description": "...自包含的完整规格...",
  "owner": "",
  "status": "pending",            // pending | in_progress | completed | blocked
  "blocked_by": ["t_xxx"],        // 依赖的任务 id
  "result": "",
  "created_at": "...", "updated_at": "..."
}
```

邮箱消息：

```json
{"id": "m_...", "from": "researcher", "to": "team-lead",
 "text": "...", "type": "text|idle|shutdown_request|shutdown_response|permission_request",
 "ts": "...", "read": false}
```

## A.4 任务板原语（cortexia_swarm.py）

关键在 claim 的原子性。同一进程内用一把 `threading.Lock`（按 board_id 维护）就够：

```python
def claim(board, task_id, agent):
    with board_lock(board):
        t = read_task(board, task_id)
        if t["owner"] and t["owner"] != agent:  return {"ok": False, "reason": "owned"}
        if any(not is_done(board, b) for b in t["blocked_by"]):
            return {"ok": False, "reason": "blocked"}
        t["owner"] = agent; t["status"] = "in_progress"
        write_task_atomic(board, t)          # os.replace 原子写
        return {"ok": True, "task": t}
```

- `complete(board, task_id, result)`：置 completed，并扫所有 `blocked_by` 含此 id 的任务，把它从中移除（解锁下游）。
- `available(board)`：`status==pending and owner=="" and 所有 blocked_by 已完成`，供 worker 拉取。
- 写全部走 `_atomic_write`（先写 `.tmp` 再 `os.replace`），避免半截文件。

## A.5 邮箱原语

追加写用 O_APPEND 不保险（数组要读改写）。同进程用 per-inbox lock + 原子替换即可：

```python
def send(board, frm, to, text, type="text"):
    with inbox_lock(board, to):
        msgs = read_json(inbox_path(board, to), [])
        msgs.append({...,"read": False})
        atomic_write(inbox_path(board, to), msgs)
```

- `read_unread(board, agent)` 返回未读，`mark_read(board, agent, ids)` 置读。
- 轮询优先级照抄 CC：shutdown_request 先于普通消息，lead 消息先于同级 FIFO。

## A.6 常驻 worker 循环（cortexia_swarm_worker.py）

这是骨架里最该抄的部分。worker 不是一次性子代理，是**常驻线程**：

```
def run_worker(cfg):
    # cfg: {name, board, initial_prompt, model, allowed_tools, auto_approve_shutdown}
    last_result = run_one_turn(cfg, cfg.initial_prompt)
    while not abort.is_set():
        set_status(cfg, "idle")
        notify_lead_idle(cfg, last_result)          # 写进 lead 的 inbox，type=idle
        ev = wait_next(cfg)                         # 每 2s 轮询
        if ev.kind == "abort":       break
        if ev.kind == "shutdown":                   # 交给模型自己决定（照抄 CC）
            ok = model_decides_shutdown(cfg) if not cfg.auto_approve_shutdown else True
            reply_shutdown(cfg, ev, ok)
            if ok: break
            continue
        if ev.kind == "message":
            last_result = run_one_turn(cfg, ev.text)
        if ev.kind == "task":                       # 从任务板抢到的活
            last_result = run_one_turn(cfg, ev.prompt)
    set_status(cfg, "stopped")
```

`wait_next` 每轮：先看自己 inbox 有无未读 → 再看任务板 `available()` 能否 claim → 都没有就 sleep 2s。抢到任务时把任务卡拼成 prompt（`完成 task #id: subject\n description`）。

每个 worker 自己的一轮对话：

- 复用 `run_tool_loop`（`run_loop=run_tool_loop` 注入口，和 `run_subagent` 同法，避免跨模块导入带连字符文件名）。
- 每轮一个独立 `threading.Event` 做「只停这一轮」的 work-abort，生命周期 Event 才是真杀整个 worker。Esc / 远程「停」打到 work-abort。
- worker 不自动把回复发给 lead，必须显式 `swarm_send`。这点照抄 CC：纯文本对别人不可见。在 worker 的 system prompt 附一段 addendum 明说。

worker 注册表：`workers.json` 记 `{name, thread_alive, state: running|idle|stopped, started_at, last_active, board}`，供 `swarm_status` 和工作台展示。进程重启时，thread 已死 → 标 `interrupted`。

## A.7 主代理（coordinator）如何用

主对话模型判断任务可拆时：

1. `swarm_board_create(name)` → 建板
2. `swarm_worker_spawn(name, initial_prompt)` × N → 起常驻 worker
3. `swarm_task_add` × M → 把活丢进任务板
4. worker 自动认领、干完把结果 `swarm_send` 给 lead
5. 主代理用 `swarm_collect(board)` 拉已完成结果（或靠 inbox 泵推到工作台）

**结果回传的两种模式，分两期：**

- 一期（MVP，同步拉取）：主代理调 `swarm_collect` / `swarm_wait(timeout)` 主动拉已完成任务的 result + 未读消息。最简单，不碰流式协议。等价于 CC 的"coordinator 等通知"，只是改成主动拉。
- 二期（异步推送）：一个 inbox 泵线程把 lead 的未读消息 drain 成 SSE `swarm_report` 事件推工作台 + 写 outbox（桌面/企微通知），并在下一轮对话的 memory block 里前置。复用 `cortexia_task_runtime` 的 `task_report` / outbox 那套。

一期就能验证骨架，二期是体验优化。

## A.8 工具清单（plugins/swarm）

| 工具 | risk | 作用 |
|------|------|------|
| swarm_board_create | normal | 建板 |
| swarm_worker_spawn | high | 起常驻 worker（起线程=执行代码） |
| swarm_worker_stop | normal | 停 worker |
| swarm_task_add / list / update | normal | 任务卡增改查 |
| swarm_task_claim | normal | 手动认领（一般 worker 自动抢） |
| swarm_send | normal | 代理间点名/广播 |
| swarm_collect | readonly | 拉已完成结果 + 未读消息 |
| swarm_status | readonly | 看板 + worker 状态 |

全部按 Tool Runtime v2 封套，写操作带 `_meta.undo`（任务卡快照）和资源锁 `swarm:<board>`。`swarm_worker_spawn` 是 high，因为起线程跑模型是真执行。

## A.9 与现有能力的关系（避免重复造）

- 和 `cortexia_task_runtime` 不冲突：task_runtime 管"一个长目标"，swarm 管"一堆并行小活"。一个 swarm 任务卡可以引用一个 task_runtime 任务（task_id 写进 description），但两者状态机独立。
- 和 `external-agent` 不冲突：外部 CLI agent 是跨进程外派；swarm 是进程内 worker。可以共存——一个 worker 里再调 external-agent。
- 和 `cortexia_jobs` 有重叠（都是后台线程 + 进度/取消）。设计上 worker 的每轮对话**可以被登记成一个 job**，复用 job 的取消/超时传播，但 worker 的常驻循环本身不是 job。落地时优先复用 `cortexia_abort` 的检查点和 job 的 cancel_for_task。

## A.10 明确不做

- 不做 tmux / iTerm2 pane 后端
- 不做跨进程 / 跨机（bridge、UDS）
- 不做跨进程文件锁（进程内 threading.Lock 足够）
- 不做启动即默认并行；swarm 是可选能力，平时不启用

## A.11 验证

- 单元：claim 原子性（两线程抢同一卡只一人成）；blocked_by 解锁；邮箱 send/read/mark。
- 集成：1 lead + 2 worker + 4 任务卡，两 worker 自动认领、完成、通知 lead；lead `swarm_collect` 拿到全部结果。
- 回归：不影响现有 subagent / task_runtime / job / external-agent 测试。

## A.12 风险

- 线程 + 常驻循环的收尾容易漏（CC 的 runner 光异常收尾就几百行）。落地必须保证：abort 时线程能退、worker 状态能落、不留僵尸线程。
- 模型"会不会用"是成败关键。coordinator prompt（照抄 CC `coordinatorMode.ts` 的骨架：四阶段、禁止懒代理、禁止 worker 互相盯梢、continue vs spawn）必须一起写，否则多代理只会变成乱开线程。

---

# B. 上下文压缩

## B.1 现状与目标

现状（`cortexia-ai.py`）：
- `_clear_old_tool_results`：单条旧 tool 结果压成头 600 字预览，保留最近 6 条。已有，保留。
- `_compact_tool_messages`：字符超 `TOOL_LOOP_CONTEXT_BUDGET=120000` 时，`head[0] + LLM 摘要(中段) + tail[10]`。每次压缩都新调一次 LLM 重摘要中段。

问题：每压一次都要重新总结，贵且有损；早期已经沉进 `cortexia_session_memory` 的结论没有复用。

目标（三项）：
1. 会话记忆驱动的压缩：用增量维护的 session notes 当压缩锚点，替代"每次重摘要"
2. 压缩后清理：清掉被压缩作废的缓存/计数器
3. 收益递减续写：把硬件那种粗糙的 `hw_continuations` 换成带判据的 token/字符预算续写

## B.2 会话记忆驱动压缩（核心）

照 `sessionMemoryCompact.ts` 的思路，但适配我们的 OpenAI 风格消息（assistant.tool_calls[{id}] ↔ tool.tool_call_id）。

新增 `snapshot_compact(messages, notes, summarized_upto, cfg) -> list`：

```
输入:
  messages          当前消息列表
  notes             cortexia_session_memory 的四节笔记（可能为空/模板）
  summarized_upto   已并入 notes 的最后一条消息下标（本地循环内维护）
  cfg: keep_min_chars=25000, keep_max_chars=90000,
       keep_min_text_msgs=5, budget=120000

1. 若 notes 为空或等于模板 → 返回 None（退回 legacy _compact_tool_messages）
2. start = summarized_upto + 1
3. 从 start 统计尾部 tokens/chars 与含文本的消息数
4. 若不足 keep_min 且未到 keep_max → start 向前扩，直到两个下限都满足或撞 keep_max
   （向前扩需要 floor：上一次 compact 边界之后，避免把老摘要又卷回来）
5. start = adjust_for_tool_pairs(messages, start)
6. 产出:
   [summary_user_message(notes)] + messages[start:]
   summary 内容:
     "这是本会话到目前为止的进展笔记，把它当作已确立的背景，直接继续：\n<session-notes>...</session-notes>"
7. 返回新列表
```

`adjust_for_tool_pairs` 是本设计最易错的地方，必须做对：

- 若 kept 段里有 `role=tool` 的 `tool_call_id=C`，则携带该 C 的 `assistant.tool_calls` 消息必须在 kept 段里；
- 若 start 落点正好是 `tool` 消息，向前挪到它的 assistant；
- 否则 API 会报 "orphan tool_result / tool_use 不存在"。

伪代码：

```python
def adjust_for_tool_pairs(messages, start):
    needed = {m["tool_call_id"] for m in messages[start:] if m["role"]=="tool"}
    have = set()
    for m in messages[start:]:
        if m["role"]=="assistant":
            have |= {c["id"] for c in (m.get("tool_calls") or [])}
    needed -= have
    i = start - 1
    while i >= 0 and needed:
        m = messages[i]
        if m["role"]=="assistant":
            ids = {c["id"] for c in (m.get("tool_calls") or [])}
            if ids & needed:
                start = i; needed -= ids
        i -= 1
    return start
```

压缩策略选择（替换现在 `_compact_tool_messages` 内部的判断）：

```
if chars <= budget: 不动
else:
    r = snapshot_compact(...)          # 优先
    if r is None: r = legacy_llm_summary(...)   # 退回现在的中段摘要
    if r None or 仍超预算: r = prune(...)        # 最后兜底
```

失败链和现在一致（不中断循环），只是前面多了一层"能复用 notes 就复用"。

## B.3 session notes 的时点标记（让它能当锚点）

`cortexia_session_memory.py` 现在按消息条数触发更新，没有"已总结到哪"的标记。补两样：

- state.json 每会话加 `summarized_upto`（消息下标）和 `anchor_hash`（该条消息内容哈希，防列表漂移后错位）。
- 工具循环内，超过预算 1/3 时（复用现有 `task_checkpoint_fn` 那个位置）触发一次轻量 session memory 更新，并把 `summarized_upto` 更新到当前尾部。这样长工具循环里 notes 是新鲜的，`snapshot_compact` 才敢用。

注意分工：session memory 的"更新"仍是四节笔记，本设计只加"时点标记"和"loop 内刷新"，不改它的四节内容结构。

## B.4 压缩后清理（post-compact cleanup）

照 `postCompactCleanup.ts`，压缩后清掉因下标/消息 id 漂移而作废的状态。落在 `run_tool_loop` 压缩完成的那一刻：

```python
def _post_compact_cleanup(state):
    state.repeat_guard.clear()        # (tool, args) 连续重复计数
    state.cleared_tool_marks.clear()  # 旧工具结果清理标记
    state.last_api_tokens = None      # 上次 token 计数基于旧消息，作废
    # 保留：停滞看门狗、质量指标看门狗（它们衡量的是行为，不依赖消息 id）
```

划重点：**不清**停滞/质量看门狗计数（那些是"这轮有没有真进展"的判据，清了等于作弊）。只清"按消息/tool id 索引"的东西。

## B.5 收益递减续写（token budget）

照 `query/tokenBudget.ts`。现在硬件流程是 `hw_continuations < hw_cont_limit` 硬数步数。换成通用判据：

```python
COMPLETION = 0.9; DIMINISH_ABS = 500  # 字符版：阈值按字符折算
def check_budget(tracker, budget_chars, turn_chars):
    if budget_chars <= 0: return STOP
    pct = turn_chars / budget_chars
    delta = turn_chars - tracker.last
    diminishing = (tracker.continuations >= 3
                   and delta < DIMINISH_ABS and tracker.last_delta < DIMINISH_ABS)
    if not diminishing and pct < COMPLETION:
        tracker.continuations += 1; tracker.last = turn_chars; tracker.last_delta = delta
        return CONTINUE, nudge(pct)          # 注入"还能继续，别停"的提醒
    return STOP, completion_event(diminishing=diminishing, pct=pct)
```

语义：还没到 90% 预算且不是在打转（连续 3 次续写、每次新增内容都很少）就继续；否则停。这正好补上"硬件步数续段"的粗糙——从"续几段"变成"内容还在长就续、在打转就停"。

集成：`run_tool_loop` 里把现在的 `hw_continuations` 逻辑替换成 `check_budget`，`budget_chars` 用 `tool_loop` 配置里的预算（硬件任务给大值）。步数硬上限（max_steps）继续保留做最后保险。

## B.6 配置

`.cortexia/config.json` 新增：

```json
"compact": {
  "strategy": "auto",              // auto | session_memory | legacy
  "keep_min_chars": 25000,
  "keep_max_chars": 90000,
  "keep_min_text_messages": 5,
  "session_memory_refresh_steps": 8,
  "budget_chars": 120000
}
```

给了显式默认值，缺省时行为等同现在（不会因为没配置就崩）。

## B.7 文件改动

- `cortexia-ai.py`：新增 `snapshot_compact` / `adjust_for_tool_pairs` / `_post_compact_cleanup` / `check_budget`；改 `_compact_tool_messages` 里加 snapshot 优先分支；替换 `hw_continuations` 为 `check_budget`。
- `cortexia_session_memory.py`：state.json 加 `summarized_upto` / `anchor_hash`；加 `mark_summarized(session, index, hash)`。
- `.cortexia/config.json`：加 `compact` 块。

不新增独立模块（除上面这两个文件的改动），改动面可控。

## B.8 验证

- 单元：
  - `adjust_for_tool_pairs`：构造"start 落在 tool 消息 / 跨消息 id"两种场景，断言不出 orphan。
  - `snapshot_compact`：notes 为空 → None；正常 → 保留最近 ≥min、丢弃旧、summary 前置、tool 对完整。
  - `check_budget`：连续打转 3 次 → STOP(diminishing)；正常增长 → CONTINUE 到 90%。
- 回归：`python cortexia_recall_eval.py --top-k 8` 基线不变（压缩不碰召回打分）；现有 tool_loop 测试全过。
- 真实：跑一个长工具循环（硬件快照），对比压缩前后 token/字符、答案质量、工具对完整性。

## B.9 风险

- tool 对拆散是硬伤，`adjust_for_tool_pairs` 必须有单测兜底，宁可比必要多保留几条消息，也不能产出 orphan。
- session notes 可能滞后或为空。所以设计成"有就复用，没有就退回 legacy"，绝不因为 notes 不行而卡死。
- 压缩后清理别误伤看门狗（B.4 已划界）。

---

# 建议落地顺序

1. B（上下文压缩）：自包含在现有文件，先做，收益立竿见影、回归好测。
2. A（协调骨架）：新模块，先做 MVP 同步拉取那条线，跑通 1 lead + 2 worker + 任务板抢占，再考虑异步推送。

两批都做完，把结论并进 CLAUDE.md（压缩改 `run_tool_loop` 一节、协调骨架单独开一节），本文件即可删。

---

# 落地状态（已完成 MVP）

## B 上下文压缩

- `cortexia-ai.py`：新增 `_compact_with_notes`（会话记忆驱动，写回 notes）、`check_budget` /
  `new_budget_tracker` / `_post_compact_cleanup`；`_compact_tool_messages` 加 `session_id`
  参数并优先走 notes 路径；`run_tool_loop` 里压缩后 `_post_compact_cleanup`、步数用尽时
  走 `check_budget`（配置了 char_budget 才启用，否则退回硬件固定续段）、累计 `output_chars`。
- `cortexia_session_memory.py`：新增 `save_raw()`（直接落盘已整理笔记，供压缩写回）。
- 后备策略：没 session_id / notes 空 / LLM 失败 → 退回旧整段摘要 → 再退回头尾裁剪，绝不中断循环。

## A 协调骨架

落地与原设计的偏差（以代码为准）：

- 工具没做成独立 `plugins/swarm` 插件，而是像 `subagent` 一样在 `cortexia_api._execute_tool`
  里按 `swarm_*` 特判——因为 spawn 需要 cfg / `cx.run_tool_loop` / 会话与权限上下文，插件层拿不到。
- worker 每轮复用 `run_subagent`（只读子代理）跑一次，而非直接 `run_tool_loop`；worker 自动
  把结果以 `type=result` 写回 lead 邮箱（不要求 worker 自己 SendMessage），减少模型负担。
- `cortexia_swarm.py` + `cortexia_swarm_worker.py` 为新增模块。

## 验证

- `check_budget`（增长续写/90% 停/零预算停/收益递减停）、`_post_compact_cleanup`、
  `_compact_with_notes`（notes 复用、无 session 退回）单测通过。
- 召回评测基线不变：all hit@1=0.25 hit@3=0.25 covered=1.00。
- `tests/test_tool_loop_delivery.py` 14/14、`tests/test_plugins.py` 15/15、`test_session_extract` 全过。
- swarm：建板/加卡/claim 原子（12 线程只 1 人抢到）/blocked/complete 解锁/mailbox 收发、
  1 worker 自动认领 2 任务并回报 lead、stop 后状态 stopped，端到端通过。
- `import cortexia_api` 正常，SWARM_TOOL_SCHEMAS=8。
- 真实 LLM 端到端：1 lead + 2 worker + 2 张只读任务卡，两个 worker 并行 claim（同时 in_progress）、
  各自跑完 `run_subagent` 回报正确结果（统计 118 个 .py；总结模块），lead `drain` 收到全部
  result 消息。RUN 中暴露并修复：任务/消息 id 到毫秒会撞（同毫秒连续创建覆盖），
  改成 纳秒+随机段，500 次连续创建 500 个唯一 id。

## 待做（二期）

- worker 写能力、worker 间互发消息、模型自己决定 shutdown、inbox 泵 + SSE 推工作台。
- `config.swarm.enabled` 需要在 `config.json` 显式打开才进工具表。

