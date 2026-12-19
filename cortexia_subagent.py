#!/usr/bin/env python3
"""cortexia_subagent — 子代理

把调研类任务丢给独立的工具循环跑，主循环只收一份摘要，不被几十条工具结果污染。

同步实现：子代理跑完才返回。个人场景下够用，异步的复杂度暂时不值得。

约束：
- 子代理默认只读（read_file / list_dir / glob_files / grep_search）
- 子代理不能再开子代理（max_depth = 1）
- 子代理有自己的消息历史，不污染主循环
"""

from __future__ import annotations

from dataclasses import dataclass

READ_ONLY_TOOLS = ("read_file", "list_dir", "glob_files", "grep_search")

SUBAGENT_TOOL_SCHEMA = {
    "name": "subagent",
    "description": (
        "Delegate a research or exploration task to a sub-agent. The sub-agent runs "
        "its own tool loop with read-only tools and returns a concise summary. Use it "
        "when a task needs many file reads or searches and you only need the findings, "
        "not the raw output."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": (
                    "A self-contained task description. The sub-agent does not see the "
                    "current conversation, so include everything it needs."
                ),
            },
            "max_steps": {
                "type": "integer",
                "minimum": 1,
                "maximum": 30,
                "description": "Maximum tool steps for the sub-agent (default 12).",
            },
        },
        "required": ["task"],
    },
}

SUBAGENT_SYSTEM_PROMPT = """你是一个调研子代理。你的任务是把问题查清楚，然后给出一份简洁的结论。

规则：
- 你只能读取文件（read_file / list_dir / glob_files / grep_search），不能写入或执行命令。
- 先把相关文件找全，再逐个读关键部分。
- 最终回答要直接给结论和证据（文件路径 + 关键行），不要罗列你读过哪些文件。
- 如果查不到，明确说"未找到"，不要编造。"""

DEFAULT_SUBAGENT_STEPS = 12


@dataclass
class SubagentResult:
    ok: bool
    summary: str
    steps: int
    error: str = ""


def run_subagent(
    task: str,
    cfg: dict,
    tier: str,
    execute_tool,
    run_loop,
    max_steps: int = DEFAULT_SUBAGENT_STEPS,
    on_event=None,
) -> SubagentResult:
    """跑一个只读子代理，返回摘要。

    execute_tool(name, input) -> dict：复用主循环的工具执行器，
    但只允许只读工具（由调用方保证白名单）。
    run_loop：主循环的 run_tool_loop 函数，避免跨模块导入带连字符的文件名。
    on_event：可选的进度回调，原样透传给子代理的工具循环。
    """
    from cortexia_workspace_tools import tool_schemas

    task = (task or "").strip()
    if not task:
        return SubagentResult(ok=False, summary="", steps=0, error="任务描述为空")

    max_steps = max(1, min(int(max_steps or DEFAULT_SUBAGENT_STEPS), 30))
    tools = tool_schemas(READ_ONLY_TOOLS)

    try:
        summary, trace = run_loop(
            cfg,
            tier,
            SUBAGENT_SYSTEM_PROMPT,
            task,
            tools,
            execute_tool,
            max_steps=max_steps,
            session_id="subagent",
            on_event=on_event,
        )
    except Exception as exc:
        return SubagentResult(ok=False, summary="", steps=0, error=f"子代理执行失败: {exc}")

    if summary.startswith("ERROR:"):
        return SubagentResult(ok=False, summary="", steps=len(trace), error=summary)

    return SubagentResult(ok=True, summary=summary, steps=len(trace))
