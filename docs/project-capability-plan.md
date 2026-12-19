# Cortexia 项目能力升级方案

目标：让 Cortexia 从"能跑工具循环"变成"能独立做项目"，对标 Claude Code / DeepSeek Harness 的核心能力。

分四步，每步独立可用，按依赖顺序推进。

---

## 第一步：放开步数与工作区（半天）

### 1.1 步数上限 6 → 40

**现状**：`cortexia-ai.py:816` `TOOL_LOOP_MAX_STEPS = 6`。真实任务经常需要 20+ 步。

**改法**：
- 常量改为 40
- 配套：`TOOL_LOOP_CONTEXT_BUDGET` 从 60000 提到 120000（约 4 万 token），否则步数一多必然触发压缩
- 压缩保留条数 `TOOL_LOOP_RETAIN_MESSAGES` 从 6 提到 10，保证压缩后仍有足够上下文

**风险**：步数多 = token 消耗多。缓解：
- 重复调用守卫已在，卡循环会被提醒
- 压缩已能兜底
- 步数用尽时的收尾提示保留

**验收**：跑一个需要 10+ 步的任务（比如"读 3 个文件，找出共同问题，改掉，再验证"），能完整走完。

### 1.2 工作区可配置到项目根

**现状**：`cortexia_workspace.py:21` 硬编码 `DEFAULT_WORKSPACE = VAULT_DIR / "workspace"`，AI 改不了 Cortexia 自己的代码。

**改法**：
- 新增配置项 `.cortexia/config.json` 里的 `workspace_root`
- `Workspace.__init__` 优先级：显式参数 > 环境变量 `CORTEXIA_WORKSPACE` > 配置项 > 默认 `workspace/`
- 新增一个"工作区切换"的 CLI：`python cortexia-ai.py workspace set <路径>` / `workspace show`

**安全边界**（重要，不能省）：
- 项目根模式下，`.git/`、`.env`、`.cortexia/config.json`、`node_modules/` 一律只读或拒绝写入
- 写入 `.py` 文件（自修改）仍然走 `confirm_self_modification` 审批
- `deny` 规则不变，危险命令照样拦截

**为什么需要**：Claude Code 的核心价值是"能改自己的项目"。Cortexia 现在只能改 `workspace/` 里的东西，这是最大的能力断层。

**验收**：让 Cortexia 改一个 `cortexia-ai.py` 里的注释，能成功且需要审批。

---

## 第二步：Plan Mode（1-2 天）

### 目标

模型先出计划，用户批准后才动手。避免"直接开干发现方向错了"。

### 设计

**新增工具 `exit_plan_mode`**：
```json
{
  "name": "exit_plan_mode",
  "description": "Present your plan to the user for approval before executing.",
  "input_schema": {
    "type": "object",
    "properties": {
      "plan": {"type": "string", "description": "Markdown plan: what you will do, which files, in what order"}
    },
    "required": ["plan"]
  }
}
```

**状态机**：
```
plan_mode 开启
  → 模型只能调用只读工具（read/list/glob/grep）
  → 模型调 exit_plan_mode(plan)
  → 用户审批（复用 PermissionBroker）
      ├─ 批准 → 关闭 plan_mode，继续执行
      └─ 拒绝 + 反馈 → 保持 plan_mode，反馈注入对话
```

**接入点**：
- `ToolPermission` 增加 `plan_mode` 标志
- plan_mode 下，`READ_ONLY_ACTIONS` 之外的工具直接拒绝，并提示"先提交计划"
- `exit_plan_mode` 走 `PermissionBroker`，UI 已有审批弹窗，不用改前端

**触发方式**：
- 用户显式说"先出计划" → 路由层识别
- 或者前端加一个开关（复用现有 tool_mode 选择器旁边）

### 验收

说"先出计划再改"，模型只读不写，出计划后等审批，批准后才动手。

---

## 第三步：子代理（3-5 天）

### 目标

把"调研类"任务丢给子代理并行跑，主循环不被阻塞。

### 设计

**新增工具 `subagent`**：
```json
{
  "name": "subagent",
  "description": "Delegate a research or exploration task to a sub-agent. Returns its findings.",
  "input_schema": {
    "type": "object",
    "properties": {
      "task": {"type": "string", "description": "Self-contained task description"},
      "tools": {"type": "array", "items": {"type": "string"}, "description": "Tools the sub-agent may use (default: read-only)"}
    },
    "required": ["task"]
  }
}
```

**最小实现（同步版）**：
- 子代理 = 一次独立的 `run_tool_loop` 调用
- 工具集默认只给只读组（read_file/list_dir/glob_files/grep_search）
- 独立 messages，不污染主循环
- 返回子代理的最终文本作为工具结果

**进阶（异步版）**：
- 子代理跑在线程池，立即返回 `{"status": "started", "id": "sub_xxx"}`
- 新增 `subagent_status(id)` / `subagent_result(id)` 工具
- 完成后往主循环注入完成通知

**建议先做同步版**：个人场景下，同步子代理已经能解决"调研不污染主上下文"的问题，异步的复杂度（线程管理、取消、状态同步）暂时不值得。

**关键约束**：
- 子代理不能再开子代理（max_depth = 1）
- 子代理的 token 消耗要计入总量，防止失控
- 子代理默认只读，需要写权限必须显式声明

### 验收

问"帮我调研 workspace 里所有 Python 文件的共同模式"，主循环只收到一份摘要，而不是几十条工具结果。

---

## 第四步：流式输出（2-3 天）

### 目标

工具执行过程实时可见，而不是等全部跑完才一次性返回。

### 现状

`cortexia_api.py` 的 `/chat` 是同步的，WebSocket 虽然有 `/ws/{session_id}` 但内部还是 `run_in_executor` 跑完整流程。

### 设计

**事件流**：
```
tool_start   {name, input}
tool_result  {name, ok, preview}
assistant_delta {text}
done
```

**实现路径**：
1. `run_tool_loop` 增加 `on_event` 回调参数
2. `_process_chat` 透传回调
3. WebSocket 端点把回调转成 `send_json`
4. 前端 session 页消费事件流，实时渲染

**难点**：
- LLM 调用本身要支持流式（现在 `call_llm_with_tools` 是阻塞的）
- 流式 + 工具调用混合时，要处理"文本流到一半开始调工具"

**建议**：先做工具事件流（tool_start / tool_result），不做 LLM token 流式。这样改动小，用户已经能看到"它在干什么"。

### 验收

Web 会话页能看到工具调用的实时进度，而不是转圈等 30 秒。

---

## 依赖关系

```
第一步（步数+工作区）
  └→ 第二步（plan mode）需要第一步的工作区放开才有意义
  └→ 第三步（子代理）需要第一步的步数放开，否则子代理也没几步
  └→ 第四步（流式）独立，但步数一多就越需要
```

## 建议节奏

1. 第一步今天做完，立刻能感知到变化
2. 第二步一周内做完，改代码前有确认
3. 第三步和第四步看实际使用情况，不急着做

## 不做的事

- **不做完整的 Cordis 式插件系统**：对 Python 个人项目是过度设计
- **不做多用户/多租户**：单用户场景用不上
- **不做沙箱进程隔离**：Windows 上成本太高，靠权限层 + deny 规则足够
