---
name: external-agent
description: 当用户要把任务派给本机外部 agent 平台（WorkBuddy / CodeBuddy CLI、Trae CN）执行、查进度或验收结果时使用，走 external-agent 插件的 ext_* 工具
enables:
  - ext_platforms
  - ext_dispatch
  - ext_status
  - ext_accept
  - ext_cancel
---

# 外部 Agent 平台调度

把任务派给本机装好的外部 CLI agent，Cortexia 负责派发、监督和验收。
插件在 `plugins/external-agent/`，调度逻辑在 `cortexia_external_agent.py`。

## 当前平台

- `codebuddy`：WorkBuddy CLI（CodeBuddy Code），`-p` 非交互 + stream-json 进度。
- `codebuddy-sdk`：WorkBuddy Python SDK（`pip install codebuddy-agent-sdk` 一个包即用，
  自带 headless 二进制，复用同一份登录态）。**最省事，默认启用**，优先用它。
- `trae`：Trae CN 的 CLI 只能打开 IDE 窗口，不是无头 CLI，暂不支持派发。

不确定本机有哪些平台时先调 `ext_platforms`。

## 配置规范（External Agent Spec v1）

配置文件 `.cortexia/external_agents.json`：`{"version":1,"agents":[...]}`，
每个 agent 是 `{id, name, adapter, enabled, command, model, permission_mode, max_turns,
timeout_seconds, extra_args, env}`。adapter 目前有 `codebuddy_cli`（WorkBuddy CLI）、
`codebuddy_sdk`（WorkBuddy Python SDK，`pip install codebuddy-agent-sdk` 一个包即用，
默认启用，`platform="codebuddy-sdk"`）和 `trae_cli`（仅占位）。完整规范见
`docs/external-agent-spec.md`，机器可读版：`python cortexia-ai.py external-agent spec`。
新增同协议平台用 `external-agent agent-add --json '{...}'` 加一条 agent 即可，不用改代码。
SDK 方式最省事：装包就自动可用，不需要配 CLI 路径。

## 用户要改配置

用户说「换个模型」「调超时」「CLI 路径不对」「配置一下 WorkBuddy」这类需求时，告诉用户去
Desktop 设置页 → **外部智能体**（`/settings/agents`）修改，可点「测试连接」检查 CLI
是否可用、是否已登录。等价命令：
`python cortexia-ai.py external-agent show | save --json '{...}' | test`。
配置写在 `.cortexia/external_agents.json`；`codebuddy_path` 留空则自动查找。

## 标准流程

1. 派发：`ext_dispatch(task="自包含的任务描述")`，返回 `run_id`，后台执行。
   - 不传 `cwd`：在独立临时目录 `.cortexia/external_runs/workspaces/<run_id>/` 跑，不碰现有工程。
   - 要改已有工程才传 `cwd`，且必须是用户明确指定的目录。
   - `context` 放外部 agent 看不到的背景（它看不到链图和当前对话）。
   - 可选 `model`（如 `deepseek-v4.1-flash`）和 `max_turns` 控制成本。
2. 查进度：`ext_status(run_id=...)`，看 `status`（running/succeeded/failed/timeout/cancelled/interrupted）、
   `steps`、`result`、`error`。
3. 验收：结束后调 `ext_accept(run_id=..., expect_files=[...])`。
   - 优先客观检查（期望文件存在、工程 test/build），否则 LLM 评审。
   - 通过后自动写回链图（`write_back.tail_id`）。
   - `mode="manual"` 只标记待人工确认。
4. 不要并行派很多个同一平台的任务；免费额度有限，一次 1-2 个。

## 失败原因怎么看

`error` 里会带可读的分类：`error_max_turns`（超过轮次，可调大 `max_turns`）、
`error_during_execution`、`error_max_budget_usd`（超预算），以及 `errors_info` 的
`auth`（未登录/凭据过期）、`quota`（额度用尽）、`network`（网络）、`model_service`。
`auth` 请用户在终端运行 `codebuddy` 完成 `/login`，Cortexia 不自动登录。

## 回复怎么写

- 派发后先回报 `run_id` 和它正在做什么，不要谎称已经完成。
- 验收结论按 `acceptance.status` 念：passed / failed / needs_review，并带 `reason`。
- 运行失败（failed/timeout/interrupted）时把 `error` 原文带上。

## 常见失败

- 「找不到 codebuddy / cbc」→ 本机没装或不在 PATH；让用户在 `.cortexia/external_agents.json`
  配 `codebuddy_path`。
- 结果里出现「Authentication required」→ 用户没登录 CLI，让用户先在本机终端登录一次。
- `needs_review` → 没配置验收模型且没有客观检查；请用户人工看 `log_path`。

最后校验: 2026-12-20
