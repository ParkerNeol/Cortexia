_DIM = "\033[2m"
_RST = "\033[0m"

#!/usr/bin/env python3
"""cortexia-engine — 统一执行引擎

从 cortexia_agent.py 提取的核心执行循环，可被 session.py 和 agent.py 共用。

两种执行模式：
1. API 原生工具调用（backend 支持 function calling 时）
2. 直接执行（LLM 描述工具调用意图后，Python 直接执行）

用法：
    from cortexia_engine import execute_with_tools
    result = execute_with_tools(
        vault_dir=Path("."),
        user_message="检查这个目录",
        system_prompt="...",
        call_llm_fn=my_llm_func,
    )
"""

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

# 工具模块
from cortexia_tools import (
    TOOLS,
    TOOL_FUNCTIONS,
    execute_tool,
    confirm_operation,
    summarize_args,
)

# 意图模块
from cortexia_intent import Intent

# ---------------------------------------------------------------------------
# 工具执行上下文
# ---------------------------------------------------------------------------

_MAX_TOOL_ITERATIONS = 15


class ToolContext:
    """工具执行上下文，跟踪本轮执行的工具调用和结果。"""

    def __init__(self, vault_dir: Path, auto_yes: bool = False):
        self.vault_dir = vault_dir
        self.auto_yes = auto_yes
        self.tool_calls: list[dict] = []  # 执行过的工具调用记录
        self.results: list[dict] = []     # 执行结果
        self.errors: list[str] = []       # 错误记录

    def execute_one(self, tool_name: str, tool_input: dict) -> dict:
        """执行一个工具调用并记录。"""
        # 权限检查（读类工具自动放行）
        if not confirm_operation(tool_name, tool_input, self.auto_yes):
            result = {"error": "Operation cancelled by user"}
        else:
            summary = summarize_args(tool_name, tool_input)
            print(f"{_DIM}  [wrench] {tool_name}({summary}){_RST}")
            result = execute_tool(tool_name, tool_input, self.vault_dir)

        # 记录
        record = {
            "tool": tool_name,
            "input": tool_input,
            "result": result,
        }
        self.tool_calls.append(record)
        self.results.append(result)

        if "error" in result:
            self.errors.append(f"{tool_name}: {result['error'][:200]}")
            print(f"{_DIM}  [warn]  {result['error'][:200]}{_RST}")
        else:
            self._print_result_summary(tool_name, result)

        return result

    def _print_result_summary(self, tool_name: str, result: dict):
        """打印执行结果的简短摘要。"""
        if tool_name == "read":
            content = result.get("content", "")
            lines = content.count("\n") + 1 if content else 0
            print(f"{_DIM}  [ok] {lines} 行, {len(content)} 字符{_RST}")
        elif tool_name in ("write", "edit"):
            print(f"{_DIM}  [ok] {result.get('path', '?')}{_RST}")
        elif tool_name == "glob":
            files = result.get("files", [])
            print(f"{_DIM}  [ok] {len(files)} 个文件匹配{_RST}")
        elif tool_name == "grep":
            count = result.get("count", 0)
            print(f"{_DIM}  [ok] {count} 个匹配{_RST}")
        elif tool_name == "bash":
            ec = result.get("exit_code")
            out = result.get("stdout", "")
            err = result.get("stderr", "")
            status = "[ok]" if ec == 0 else "[warn]"
            print(f"{_DIM}  {status} exit_code={ec}, stdout={len(out)} chars, stderr={len(err)} chars{_RST}")
        elif tool_name == "search_vault":
            notes = result.get("notes", [])
            print(f"{_DIM}  [ok] {len(notes)} 条知识笔记匹配{_RST}")
        elif tool_name == "search_experience":
            notes = result.get("notes", [])
            print(f"{_DIM}  [ok] {len(notes)} 条经验匹配{_RST}")
        elif tool_name == "read_cloud":
            clouds = result.get("clouds", [])
            print(f"{_DIM}  [ok] {len(clouds)} 个知识领域{_RST}")

    def get_summary_text(self) -> str:
        """生成本轮工具执行的文本摘要（注入 LLM 上下文用）。"""
        if not self.tool_calls:
            return ""

        lines = ["\n\n[工具执行结果]"]
        for i, record in enumerate(self.tool_calls, 1):
            tool = record["tool"]
            inp = record["input"]
            res = record["result"]

            # 输入摘要
            inp_str = summarize_args(tool, inp)

            if "error" in res:
                lines.append(f"  {i}. {tool}({inp_str}) → 失败: {res['error'][:300]}")
            else:
                # 输出摘要
                if tool == "read":
                    content = res.get("content", "")
                    lines.append(f"  {i}. {tool}({inp_str}) → {len(content)} 字符")
                    # 附上内容摘要（前 500 字符）
                    if content:
                        lines.append(f"     内容: {content[:500]}")
                elif tool == "bash":
                    stdout = res.get("stdout", "")[:300]
                    stderr = res.get("stderr", "")[:200]
                    ec = res.get("exit_code", -1)
                    lines.append(f"  {i}. {tool}({inp_str}) → exit_code={ec}")
                    if stdout:
                        lines.append(f"     stdout: {stdout}")
                    if stderr:
                        lines.append(f"     stderr: {stderr}")
                elif tool == "glob":
                    files = res.get("files", [])
                    lines.append(f"  {i}. {tool}({inp_str}) → {len(files)} 个文件")
                    if files:
                        lines.append(f"     文件: {' '.join(files[:10])}")
                elif tool == "grep":
                    results_list = res.get("results", [])
                    lines.append(f"  {i}. {tool}({inp_str}) → {len(results_list)} 个匹配")
                    for r in results_list[:5]:
                        lines.append(f"     {r['file']}:{r['line']} {r['match'][:100]}")
                elif tool == "search_vault":
                    notes = res.get("notes", [])
                    lines.append(f"  {i}. {tool}({inp_str}) → {len(notes)} 条笔记")
                    for n in notes[:3]:
                        lines.append(f"     - {n.get('title', '?')} (score: {n.get('score', 0):.2f})")
                elif tool == "search_experience":
                    notes = res.get("notes", [])
                    lines.append(f"  {i}. {tool}({inp_str}) → {len(notes)} 条经验")
                    for n in notes[:3]:
                        lines.append(f"     - {n.get('title', '?')} (conf: {n.get('confidence', 0):.2f})")
                else:
                    lines.append(f"  {i}. {tool}({inp_str}) → 完成")

        if self.errors:
            lines.append(f"\n  [错误摘要] {len(self.errors)} 个错误:")
            for e in self.errors[:3]:
                lines.append(f"    - {e}")

        return "\n".join(lines)


# ---------------------------------------------------------------------------
# LLM 规划执行模式（不依赖 API function calling）
# ---------------------------------------------------------------------------

_TOOL_PLANNING_PROMPT = """你是一个任务规划器，负责将用户的请求拆解为工具调用。

可用工具：
{tools_description}

系统环境：Windows (Git Bash)
- 知识语义搜索优先用 search_vault 工具（关键词相关度检索，比 grep 更智能）
- 列出文件用 glob 工具（支持 **/* 递归匹配）
- 执行简单命令用 bash（如 dir, ls, python, git）

本仓库目录结构：
- vault 根目录: cortexia-ai.py, cortexia-session.py 等 Python 源码
- 待处理/: 待处理的原始文件（.docx, .md, .txt 等）
- 知识/: 按主题归档的知识笔记（含经验笔记，靠 frontmatter type 区分）
- 准知识/: 已验证的跨领域知识
- web_search: 搜索网络获取最新信息
- web_fetch: 获取指定网页内容
- mcp_call: 调用 MCP 服务器的工具（需先 mcp_list 查看可用工具）
- mcp_list: 列出所有 MCP 服务器和工具
- search_academic: 搜索学术论文（arXiv + Semantic Scholar）
- fetch_paper: 获取论文详细信息（引用、参考文献、TLDR）
- graph_add_edge: 添加实体间关系（论文引用概念等）
- graph_query: 查询图谱关系（邻居/路径/统计）
- graph_context: 编译实体上下文（含邻居关系）
- review: 跨模型审稿（调用第二 LLM 做代码/想法审查、对抗性质疑）
- review_config: 检查审稿配置
- ingest_paper: 摄入论文（arXiv URL/ID/PDF → 提取元数据+内容+生成笔记+图谱关联）
- check_novelty: 新颖性检测（多源检索 + 第二 LLM 评估研究想法的新颖性）

内置命令（通过 bash 调用 python cortexia-ai.py）：
- python cortexia-ai.py ingest -f <文件路径>  处理单个待处理文件（提取为笔记）
- python cortexia-ai.py ingest                 处理所有待处理文件
- python cortexia-ai.py chat -t "文本"         对话输入，自动提取笔记
- python cortexia-ai.py fuse                   对抗融合分析
- python cortexia-ai.py wander                 随机漫步发现笔记间联系

规则：
1. 优先用 glob（**/* 递归匹配）而不是 bash 来查找文件
2. 每步只做一件事，步骤要少而精确
3. 用户问"有没有待处理文件" → glob("待处理/*")
4. 用户要求"处理"或"提取"文件 → 用 bash 调用 python cortexia-ai.py ingest
5. **用户检查"目录"/"文件夹"/"当前目录"/"文件列表" → 用 glob 查看内容，绝对不用 search_vault**
6. 全局搜索用 glob("**/*") 或 glob("知识/**/*")
7. search_vault 只用于搜索知识内容（概念、笔记），不用来查看文件目录
8. 不要做额外猜测，只执行用户明确要求的操作
9. 用户搜索论文/学术文献 → 用 search_academic（不需要 bash）

输出格式（只输出 JSON，不要其他内容）：
{{
  "steps": [
    {{"tool": "工具名", "input": {{"参数名": "参数值"}}, "reason": "简短理由"}}
  ]
}}

用户请求："""


def _build_tools_description() -> str:
    """生成供 LLM 阅读的工具描述文本。"""
    lines = []
    for t in TOOLS:
        name = t["name"]
        desc = t["description"]
        params = list(t.get("input_schema", {}).get("properties", {}).keys())
        lines.append(f"- {name}: {desc}")
        lines.append(f"  参数: {', '.join(params)}")
    return "\n".join(lines)


def _plan_with_llm(user_message: str, intent: Intent, call_llm_fn) -> list[dict]:
    """用 LLM 生成执行计划（工具调用步骤列表）。"""
    prompt = _TOOL_PLANNING_PROMPT.format(
        tools_description=_build_tools_description()
    ) + f"\n{user_message}"

    try:
        result = call_llm_fn(prompt)
        if not result:
            return _fallback_plan(intent)

        result = result.strip()
        if result.startswith("```"):
            lines = result.split("\n", 1)
            result = lines[1] if len(lines) > 1 else result
            result = result.rsplit("\n```", 1)[0] if "\n```" in result else result

        data = json.loads(result)
        steps = data.get("steps", [])
        if steps and isinstance(steps, list):
            return steps
    except Exception:
        pass

    return _fallback_plan(intent)


def _fallback_plan(intent: Intent) -> list[dict]:
    """当 LLM 规划失败时，基于意图的 fallback 计划。"""
    # 根据 action 类型生成默认计划
    if intent.action == "check":
        target = intent.target or "."
        # 目录/文件检查用 glob，知识查询用 search_vault
        DIR_KW = ("目录", "文件夹", "路径", "当前", "待处理", "pending")
        if any(kw in target for kw in DIR_KW) or target in (".", "这个"):
            if "待处理" in target or "pending" in target.lower():
                return [
                    {"tool": "glob", "input": {"pattern": "待处理/*"}, "reason": "查看待处理目录内容"}
                ]
            return [
                {"tool": "glob", "input": {"pattern": "*"}, "reason": "列出当前目录内容"}
            ]
        # 其他语义查询 → 笔记检索
        return [
            {"tool": "search_vault", "input": {"query": target, "max_results": 5}, "reason": f"搜索知识库: {target}"}
        ]
    elif intent.action == "list":
        target = intent.target or "."
        return [
            {"tool": "glob", "input": {"pattern": f"{target}/**/*"}, "reason": f"列出 {target} 下的文件"}
        ]
    elif intent.action == "read":
        target = intent.target or ""
        # 检测 URL（从 target 或 raw_text 中提取）
        if not target.startswith(("http://", "https://")):
            import re as _re2
            m = _re2.search(r"https?://[^\s]+", intent.raw_text)
            if m:
                target = m.group()
        if target.startswith(("http://", "https://")):
            return [
                {"tool": "web_fetch", "input": {"url": target}, "reason": f"获取网页内容: {target[:60]}"}
            ]
        return [
            {"tool": "read", "input": {"file_path": target}, "reason": f"读取文件 {target}"}
        ]
    elif intent.action == "search":
        target = intent.target or ""
        return [
            {"tool": "search_vault", "input": {"query": target, "max_results": 5}, "reason": f"笔记检索: {target}"}
        ]
    elif intent.action == "execute":
        target = intent.target or ""
        VAGUE = frozenset(("", "任务", "命令", "脚本", "程序", "东西", "这个", "那个"))
        if target.strip() in VAGUE:
            return []  # → 走 "请指定具体操作" 兜底
        return [
            {"tool": "bash", "input": {"command": target, "description": f"执行: {target}"}, "reason": "执行用户指定的命令"}
        ]
    elif intent.action == "academic":
        target = intent.target or ""
        return [
            {"tool": "search_academic", "input": {"query": target, "max_results": 10, "source": "all"}, "reason": f"搜索学术论文: {target}"}
        ]
    elif intent.action == "graph":
        target = intent.target or ""
        if any(w in target for w in ["统计", "stats", "状态", "多少"]):
            return [
                {"tool": "graph_query", "input": {"mode": "stats"}, "reason": "查看图谱统计"}
            ]
        if any(w in target for w in ["邻居", "关联", "关系", "连接"]):
            return [
                {"tool": "graph_query", "input": {"mode": "neighbors", "node_id": target, "depth": 1, "direction": "both"}, "reason": f"查看 {target} 的关联实体"}
            ]
        return [
            {"tool": "graph_query", "input": {"mode": "stats"}, "reason": "查看图谱信息"}
        ]
    elif intent.action == "ingest":
        target = intent.target or ""
        # 尝试从消息中提取 arXiv URL 或 ID
        return [
            {"tool": "ingest_paper", "input": {"source": target}, "reason": f"摄入论文: {target[:80]}"}
        ]
    elif intent.action == "novelty":
        target = intent.target or ""
        return [
            {"tool": "check_novelty", "input": {"idea": target}, "reason": f"检测新颖性: {target[:80]}"}
        ]
    elif intent.action == "process":
        target = intent.target or ""
        VAGUE = frozenset(("", "任务", "东西", "这个", "那个", "文件", "信息", "内容"))
        if target.strip().rstrip("。，！？.,!?") in VAGUE:
            return []  # 目标模糊 → 走兜底提示
        return [
            {"tool": "glob", "input": {"pattern": "待处理/*"}, "reason": "先查看待处理目录有哪些文件"},
            {"tool": "bash", "input": {"command": "python cortexia-ai.py ingest", "description": "处理所有待处理文件"}, "reason": "调用 ingest 处理待处理文件"}
        ]
    elif intent.action == "cloud":
        # 旧云团已移除，改为查看链图与知识领域
        target = intent.target or ""
        if "重组" in target or "重排" in target or "重建" in target:
            return [
                {"tool": "bash", "input": {"command": "python cortexia-ai.py chain rebuild", "description": "重建链图缓存"}, "reason": "重建链图的引力/相关度缓存"}
            ]
        return [
            {"tool": "bash", "input": {"command": "python cortexia-ai.py chain stats", "description": "查看链图状态"}, "reason": "查看链图概况"}
        ]
    elif intent.action == "create":
        target = intent.target or "未命名"
        # 清理泛化目标词
        vague = ("", "当前对话", "当前内容", "这个对话", "这个", "文件", "笔记", "一个新文件")
        if target.strip() in vague:
            target = "笔记草稿"
        now = datetime.now()
        ts = now.strftime("%Y%m%d-%H%M%S")
        date_str = now.strftime("%Y-%m-%d %H:%M")
        note_path = f"笔记/{target}-{ts}.md"
        note_content = f"# {target}\n\n> 创建于 {date_str}\n"
        return [
            {"tool": "write", "input": {"file_path": note_path, "content": note_content},
             "reason": f"创建笔记: {target}"},
        ]
    else:
        return []


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def execute_with_tools(
    vault_dir: Path,
    user_message: str,
    intent: Intent,
    call_llm_fn: Callable,
    auto_yes: bool = False,
    system_prompt: str = "",
) -> str:
    """用工具执行用户请求，返回执行结果摘要。

    流程：
    1. 用 LLM 生成执行计划
    2. 顺序执行工具调用
    3. 返回执行结果摘要（供 LLM 生成最终回复）

    Args:
        vault_dir: 仓库根目录
        user_message: 用户原始输入
        intent: 意图分析结果
        call_llm_fn: LLM 调用函数，签名 call_llm_fn(prompt) -> str
        auto_yes: 是否自动确认危险操作
        system_prompt: 系统提示词（可选，用于上下文）

    Returns:
        执行结果文本（可注入 LLM 上下文）
    """
    ctx = ToolContext(vault_dir, auto_yes)

    # 1. 生成执行计划（优先使用 fallback 计划，稳定且可预测）
    print(f"{_DIM}\n  [brain] 正在规划执行步骤...{_RST}")

    # 对已知操作类型，直接使用 fallback 计划（跳过 LLM 规划，更稳定）
    known_actions = {"check", "list", "read", "search", "create", "edit", "delete", "analyze", "process", "execute", "academic", "graph", "ingest", "novelty", "cloud"}
    if intent.action in known_actions:
        steps = _fallback_plan(intent)
    else:
        # 未知操作类型，用 LLM 规划
        steps = _plan_with_llm(user_message, intent, call_llm_fn)
        if not steps:
            steps = _fallback_plan(intent)

    if not steps:
        hints = {
            "execute": "请指定要执行的具体命令或操作，如「运行 python 脚本」「处理待处理文件」「搜索知识库」",
            "process": "请指定要处理的具体文件或内容，如「处理待处理目录下的文件」",
        }
        hint = hints.get(intent.action, "")
        msg = "无法确定需要执行什么操作。请描述得更具体一些。"
        return f"{msg}\n{hint}" if hint else msg

    print(f"{_DIM}  [plan] 共 {len(steps)} 个步骤{_RST}")

    # 2. 顺序执行
    for i, step in enumerate(steps, 1):
        tool_name = step.get("tool", "")
        tool_input = step.get("input", {})
        reason = step.get("reason", "")

        if not tool_name or not tool_input:
            continue

        if reason:
            print(f"{_DIM}  [step {i}/{len(steps)}] {reason}{_RST}")

        ctx.execute_one(tool_name, tool_input)

        # 如果上一步出错，判断是否继续
        if ctx.errors and len(ctx.errors) >= 1:
            last_error = ctx.errors[-1]
            # 致命错误（如文件不存在）终止计划
            if "not found" in last_error.lower() or "denied" in last_error.lower():
                print(f"{_DIM}  [stop] 步骤 {i} 出现致命错误，终止执行{_RST}")
                break

    # 3. 返回执行摘要
    return ctx.get_summary_text()


# ---------------------------------------------------------------------------
# 简单工具执行（无需 LLM 规划的快速操作）
# ---------------------------------------------------------------------------

def execute_simple(
    vault_dir: Path,
    tool_name: str,
    tool_input: dict,
    auto_yes: bool = False,
) -> dict:
    """直接执行一个工具调用（无规划）。"""
    ctx = ToolContext(vault_dir, auto_yes)
    return ctx.execute_one(tool_name, tool_input)
