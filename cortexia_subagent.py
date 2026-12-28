#!/usr/bin/env python3
"""cortexia_subagent — 子代理

把调研类任务丢给独立的工具循环跑，主循环只收一份摘要，不被几十条工具结果污染。

支持单个 task 或 tasks 数组；多个任务用线程池并发执行，全部返回后汇总。

约束：
- 子代理默认只读（read_file / list_dir / glob_files / grep_search）
- 子代理不能再开子代理（max_depth = 1）
- 子代理有自己的消息历史，不污染主循环
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

READ_ONLY_TOOLS = ("read_file", "list_dir", "glob_files", "grep_search")

DEFAULT_SUBAGENT_STEPS = 12
MAX_PARALLEL_TASKS = 8
DEFAULT_MAX_WORKERS = 4

SUBAGENT_TOOL_SCHEMA = {
    "name": "subagent",
    "description": (
        "Delegate research or exploration tasks to one or more sub-agents. Each "
        "sub-agent runs its own tool loop with read-only tools and returns a concise "
        "summary. Pass multiple tasks in `tasks` to run them in parallel. Use it when "
        "a task needs many file reads or searches and you only need the findings, not "
        "the raw output."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": (
                    "A self-contained task description for a single sub-agent. The "
                    "sub-agent does not see the current conversation, so include "
                    "everything it needs."
                ),
            },
            "tasks": {
                "type": "array",
                "description": (
                    "Multiple self-contained tasks to run in parallel (at most 8). "
                    "Each item is either a task string or an object "
                    "{task, max_steps?}. Use this instead of `task` for parallel "
                    "research."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "task": {"type": "string"},
                        "max_steps": {"type": "integer", "minimum": 1, "maximum": 30},
                    },
                    "required": ["task"],
                },
            },
            "max_steps": {
                "type": "integer",
                "minimum": 1,
                "maximum": 30,
                "description": "Maximum tool steps per sub-agent (default 12).",
            },
        },
    },
}

SUBAGENT_SYSTEM_PROMPT = """你是一个调研子代理。你的任务是把问题查清楚，然后给出一份简洁的结论。

规则：
- 你只能读取文件（read_file / list_dir / glob_files / grep_search），不能写入或执行命令。
- 先把相关文件找全，再逐个读关键部分。
- 最终回答要直接给结论和证据（文件路径 + 关键行），不要罗列你读过哪些文件。
- 如果查不到，明确说"未找到"，不要编造。"""


@dataclass
class SubagentResult:
    ok: bool
    summary: str
    steps: int
    error: str = ""


def _clamp_steps(value, default: int = DEFAULT_SUBAGENT_STEPS) -> int:
    try:
        steps = int(value or default)
    except (TypeError, ValueError):
        steps = default
    return max(1, min(steps, 30))


def normalize_tasks(tool_input: dict) -> list[dict]:
    """把 tool_input 归一化成 [{task, max_steps}]，兼容 task 与 tasks。"""
    default_steps = _clamp_steps(tool_input.get("max_steps"))
    items: list[dict] = []
    raw_tasks = tool_input.get("tasks")
    if isinstance(raw_tasks, list):
        for raw in raw_tasks:
            if isinstance(raw, str):
                text, steps = raw, default_steps
            elif isinstance(raw, dict):
                text = str(raw.get("task") or "")
                steps = _clamp_steps(raw.get("max_steps"), default_steps)
            else:
                continue
            if text.strip():
                items.append({"task": text.strip(), "max_steps": steps})
    if not items:
        single = str(tool_input.get("task") or "").strip()
        if single:
            items.append({"task": single, "max_steps": default_steps})
    return items[:MAX_PARALLEL_TASKS]


def run_subagent(
    task: str,
    cfg: dict,
    execute_tool,
    run_loop,
    max_steps: int = DEFAULT_SUBAGENT_STEPS,
    task_id: str = "",
    on_event=None,
) -> SubagentResult:
    """跑一个只读子代理，返回摘要。

    execute_tool(name, input) -> dict：复用主循环的工具执行器，
    但只允许只读工具（由调用方保证白名单）。
    run_loop：主循环的 run_tool_loop 函数，避免跨模块导入带连字符的文件名。
    task_id：可选中止 token（swarm worker 用它做真实停止），透传给 run_tool_loop。
    on_event：可选的进度回调，原样透传给子代理的工具循环。
    """
    from cortexia_workspace_tools import tool_schemas

    task = (task or "").strip()
    if not task:
        return SubagentResult(ok=False, summary="", steps=0, error="任务描述为空")

    max_steps = _clamp_steps(max_steps)
    tools = tool_schemas(READ_ONLY_TOOLS)

    # session_id 留空：子代理是内部一次性任务，压缩走纯摘要，
    # 绝不把内部任务的笔记写进用户的会话记忆，避免跨任务串记忆。
    # task_id 只在非空时才透传——普通调研子代理没有中止 token，
    # 保持老调用形状，兼容不接受 task_id 的 run_loop 实现。
    loop_kwargs = dict(max_steps=max_steps, session_id="", on_event=on_event)
    if task_id:
        loop_kwargs["task_id"] = task_id
    try:
        summary, trace = run_loop(
            cfg,
            SUBAGENT_SYSTEM_PROMPT,
            task,
            tools,
            execute_tool,
            **loop_kwargs,
        )
    except Exception as exc:
        return SubagentResult(ok=False, summary="", steps=0, error=f"子代理执行失败: {exc}")

    if summary.startswith("ERROR:"):
        return SubagentResult(ok=False, summary="", steps=len(trace), error=summary)

    return SubagentResult(ok=True, summary=summary, steps=len(trace))


def run_subagents_parallel(
    items: list[dict],
    cfg: dict,
    make_execute_tool,
    run_loop,
    max_workers: int = DEFAULT_MAX_WORKERS,
    on_event=None,
) -> list[dict]:
    """并发跑多个只读子代理，按输入顺序返回结果。

    make_execute_tool() -> execute_tool：每个子代理调用一次，返回独立的只读执行器。
    on_event(event, index)：进度回调，index 是任务在输入里的位置。
    """
    if not items:
        return []
    workers = max(1, min(int(max_workers or DEFAULT_MAX_WORKERS), len(items)))

    def _one(index: int, item: dict) -> dict:
        task = item.get("task") or ""
        steps = _clamp_steps(item.get("max_steps"))

        def _event(event: dict) -> None:
            if on_event is None:
                return
            try:
                on_event(event, index)
            except Exception:
                pass

        res = run_subagent(
            task,
            cfg,
            make_execute_tool(),
            run_loop,
            max_steps=steps,
            on_event=_event if on_event is not None else None,
        )
        return {
            "index": index,
            "task": task,
            "ok": res.ok,
            "summary": res.summary,
            "steps": res.steps,
            "error": res.error,
        }

    if len(items) == 1:
        return [_one(0, items[0])]

    results: list[dict | None] = [None] * len(items)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_one, index, item): index
            for index, item in enumerate(items)
        }
        for future, index in futures.items():
            try:
                results[index] = future.result()
            except Exception as exc:
                results[index] = {
                    "index": index,
                    "task": items[index].get("task") or "",
                    "ok": False,
                    "summary": "",
                    "steps": 0,
                    "error": f"子代理执行失败: {exc}",
                }
    return [item for item in results if item is not None]
