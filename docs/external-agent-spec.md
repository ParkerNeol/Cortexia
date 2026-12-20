# 外部智能体配置规范（External Agent Spec v1）

实现：`cortexia_external_agent_spec.py`（规范化/校验/迁移）、`cortexia_external_agent.py`（执行）。
配置路径：`.cortexia/external_agents.json`（不入库，已 gitignore）。
机器可读版本：`python cortexia-ai.py external-agent spec`。

目标：像 LLM 供应商配置一样，把「一个外部智能体平台」标准化成一条 agent 配置 +
一个 adapter 类型。新增同类平台优先改配置，不写代码；新协议才新增 adapter。

---

## 1. 配置文件结构

```json
{
  "version": 1,
  "auto_accept": false,
  "agents": [
    {
      "id": "codebuddy",
      "name": "WorkBuddy（CodeBuddy Code CLI）",
      "adapter": "codebuddy_cli",
      "enabled": true,
      "command": "",
      "model": "",
      "permission_mode": "auto",
      "max_turns": 0,
      "timeout_seconds": 600,
      "extra_args": [],
      "env": {}
    }
  ]
}
```

- 顶层：`version`（当前固定 `1`）+ `agents`（数组；也兼容 `{id: agent}` map 写法）+
  `auto_accept`（可选，默认 `false`：运行结束后自动验收并写回链图，先观察再打开）。
- 写入统一使用上面结构；旧版平铺配置读取时自动升级（见 §5）。

### agent 字段

| 字段 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `id` | string | adapter 默认 id | 唯一标识，`^[a-z0-9][a-z0-9_-]{0,39}$`；派发时作 `platform` 参数 |
| `name` | string | adapter 标题 | 展示名称 |
| `adapter` | string | `codebuddy_cli` | 适配器类型，必须在 §2 注册表中 |
| `enabled` | boolean | `true` | 禁用后不出现在可派发平台里，派发会报错 |
| `command` | string | `""` | CLI 可执行文件路径或命令名；空 = 按 adapter 自动探测 |
| `model` | string | `""` | 模型 ID；空 = CLI 默认模型 |
| `permission_mode` | string | `auto` | 取值见 adapter 的 `permissionModes`；非法值回退 `auto` |
| `max_turns` | integer | `0` | 最大轮次（0 = 不限制），范围 `0..200` |
| `timeout_seconds` | integer | `600` | 单次运行超时，范围 `10..3600` |
| `extra_args` | string[] | `[]` | 追加到 CLI 参数末尾 |
| `env` | object | `{}` | 追加到子进程环境变量（不含密钥时留空） |

校验规则：
- 整数越界会被夹到范围内；枚举非法回退默认；
- `extra_args` 去空白项、全部转字符串；
- `id` 非法字符会被规整；重复 `id` 自动加 `-2`、`-3` 后缀；
- `command` 是绝对路径且不存在时保存会报错；只写命令名（如 `codebuddy`）交给 PATH 探测。

---

## 2. 适配器注册表（`AGENT_ADAPTERS`）

| adapter | 标题 | headless | 说明 |
|---------|------|----------|------|
| `codebuddy_cli` | WorkBuddy（CodeBuddy Code CLI） | 是 | `codebuddy -p <prompt> --output-format stream-json --no-session-persistence --permission-mode <mode> [--model <m>] [--max-turns <n>]`，解析 stream-json 事件流 |
| `codebuddy_sdk` | WorkBuddy（CodeBuddy Agent SDK） | 是 | `pip install codebuddy-agent-sdk` 一个包即用（包里自带 headless 二进制，约 77MB 安装包 / 180MB 二进制），复用 `~/.codebuddy` 登录态；不需要 `command`，默认启用 |
| `trae_cli` | Trae CN | 否 | CLI 只能打开 IDE 窗口，保留占位，拒绝派发 |

`adapter` 可带 `kind`（`cli` = 子进程、`sdk` = 进程内 Python 包）和 `default_enabled`
（配置里没出现该 adapter 时补的占位是否默认启用；SDK 适配器为 `true`，装包即用）。

每个 adapter 声明：
- `default_id`、`title`、`description`、`headless`
- `command_names` / `command_candidates`：自动探测（PATH 命令名 + 带环境变量/`~` 的候选路径）
- `models`、`permission_modes`、`defaults`
- `probe`：测试连接的提示词与权限模式
- `login_hint`、`note`、`missing_note`

### 新增一个平台

- **同协议（codebuddy_cli 兼容的 CLI）**：在配置里加一条 agent，指定 `id` + `adapter: codebuddy_cli` + `command` 即可，
  不用改代码。可用 `python cortexia-ai.py external-agent agent-add --json '{...}'`。
- **SDK 方式（推荐）**：`pip install codebuddy-agent-sdk` 后，`codebuddy-sdk` 平台自动出现且默认启用
  （不需要配 `command`、模型、权限模式）；派发时 `platform="codebuddy-sdk"`。
  若 SDK 包已安装但想禁用：设置页外部智能体卡片切到「已禁用」，或
  `external-agent agent-update codebuddy-sdk --json '{"enabled": false}'`。
- **新协议**：在 `cortexia_external_agent_spec.AGENT_ADAPTERS` 加一项，并在
  `cortexia_external_agent.build_cli_command` / `_run_sdk_process` / `_parse_codebuddy_event`
  补对应命令构造与事件解析。

---

## 3. 命令构造（`build_cli_command`）

```
<command> -p <prompt> --output-format stream-json --no-session-persistence
          --permission-mode <permission_mode>
          [--model <model>] [--max-turns <max_turns>]
          <extra_args...>
```

- 测连接用 `--output-format json`，忽略 `model/max_turns/extra_args`。
- 子进程环境变量 = 当前进程环境 + `agent.env`。
- 工作目录：不传 `cwd` 用 `.cortexia/external_runs/workspaces/<run_id>/`；传了 `cwd` 必须是已存在目录。

## 4. 事件协议与结果映射

读 CLI stdout 的 stream-json（每行一个 JSON 对象）：

| 事件 `type` | 提取内容 |
|-------------|----------|
| `assistant` | `message.content[].tool_use` → `run.steps[]`（`tool` + 参数摘要，最多 100 条） |
| `result` | `subtype`、`is_error`、`result`（最终回答）、`session_id`、`duration_ms`、`num_turns`、`usage`、`total_cost_usd`、`errors`、`errors_info[].category`、`permission_denials` |

`result.subtype`：`success` / `error_during_execution` / `error_max_turns` / `error_max_budget_usd`。
`errors_info[].category`：`auth` / `quota` / `network` / `model_service` / `cancelled` / `internal` → 中文失败原因。
未登录输出（`Authentication required` / `Please use /login`）识别为 `auth_required`。

### 运行状态机

`running` → `succeeded` / `failed` / `timeout` / `cancelled` / `interrupted`

- `timeout`：超过 `timeout_seconds` 被 watchdog 终止；
- `cancelled`：`ext_cancel` 或 Esc 中止（`taskkill /T /F` 杀进程树）；
- `interrupted`：后台进程已不在（后端重启等），`status()` 按 pid 存活检测后标记；
- `failed`：`is_error` / subtype 非 success / 没有 result 事件 / 非零退出且无结果。

### 运行记录

`.cortexia/external_runs/<run_id>.json` 字段：
`id` `platform` `adapter` `task` `context` `cwd` `status` `model` `created_at` `finished_at`
`pid` `session_id` `origin_session_id` `result` `error` `exit_code` `duration_ms` `num_turns` `steps` `log_path`
`acceptance` `write_back` `result_subtype` `total_cost_usd` `error_categories` `auth_required`。
`session_id` 是外部 CLI 自己的会话标识（结果事件回填）；`origin_session_id` 是发起派发的
Cortexia 会话（工作台按它过滤，`external-agent runs --session` 也按它过滤）。
原始事件流：`<run_id>.jsonl`。

## 5. 验收（`accept`）

- `status` 非成功 → `acceptance.status = failed`（method `status`）。
- `mode=auto/objective`：先做客观检查（`expect_files` 存在性 → 工程 `test`/`build` via `cortexia_project_probe`）。
- 客观检查不可用且 `mode=auto/llm`：LLM 评审（操作 `external.accept`），返回 `passed/reason/keywords`。
- 都没有 → `needs_review`（人工看日志和结果）。
- `passed` 且 `write_back=true` → 写回链图（`session_id = external:<run_id>`，关键字取显式传入 → 评审 → 规则兜底）。
- **自动验收**：配置 `auto_accept=true` 时，`_run_process` / `_run_sdk_process` 在运行
  成功结束后自动调 `accept(run_id, mode="auto")`（`_maybe_auto_accept`），失败只记日志。
  默认关闭；设置页「外部智能体」有开关。

## 6. 旧版配置兼容（迁移）

旧版平铺格式（没有 `agents`）：

```json
{"codebuddy_path": "...", "model": "...", "max_turns": 0, "permission_mode": "auto", "timeout_seconds": 600, "extra_args": []}
```

读取时自动映射为一条 `id=codebuddy, adapter=codebuddy_cli` 的 agent（`codebuddy_path → command`），
`trae_path` 映射为 `id=trae, adapter=trae_cli`。首次保存后磁盘上写回规范结构。
配置里没出现的 adapter 会自动补一条 `enabled=false` 的默认占位（如 `trae`），保证平台清单稳定。

## 7. 接口

CLI：

```bash
python cortexia-ai.py external-agent show                 # 设置页读取（平铺 view + platforms + adapters）
python cortexia-ai.py external-agent save --json '{...}'   # 保存主 agent（codebuddy）字段
python cortexia-ai.py external-agent test [--json '{...}'] # 测试 CLI 是否可用、是否已登录
python cortexia-ai.py external-agent spec                 # 输出本规范（JSON Schema + adapter 元数据）
python cortexia-ai.py external-agent list                 # 列出配置里的全部 agent
python cortexia-ai.py external-agent agent-add --json '{...}'
python cortexia-ai.py external-agent agent-update <id> --json '{...}'
python cortexia-ai.py external-agent agent-remove <id>
python cortexia-ai.py external-agent runs [--session <id>] [--active]   # 运行记录 JSON（--active 只列进行中）
python cortexia-ai.py external-agent cancel <run_id>                    # 取消运行（JSON）
```

BFF（Desktop 设置页 `/settings/agents`）：`GET/PUT /api/settings/external-agents`，
`POST /api/settings/external-agents/test`。
BFF（会话工作台）：`GET /api/external/runs?session=<id>[&active=0]`，底层调
`external-agent runs`；会话页每 3 秒轮询（没有进行中任务时 15 秒）。
`POST /api/external/cancel {run_id}` 取消外部 run；`POST /api/abort {task_id}` 只中止
该内联任务（不传 task_id 是全局急停）。

插件工具（`plugins/external-agent`）：`ext_platforms`、`ext_dispatch`、`ext_status`、
`ext_accept`、`ext_cancel`。

## 8. 安全边界

- 只走平台官方 CLI，不逆向、不自动登录、不保存账号密码或 token；登录态归 CLI 自己。
- 默认在独立临时目录执行，只有显式传 `cwd` 才碰已有工程。
- 派发前检查 `enabled`、adapter `headless`、可执行文件是否存在。

最后校验: 2026-12-20
