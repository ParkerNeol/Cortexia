#!/usr/bin/env python3
"""cortexia-agent — Autonomous agent loop for Cortexia.

Provides a Claude Code-like tool-use loop that lets Cortexia read, write,
edit files and execute shell commands autonomously.

Supports both Anthropic Claude (native tool_use) and OpenAI-compatible
backends (function calling).

Usage:
    from cortexia_agent import run_agent_task
    result = run_agent_task("Fix the bug in cortexia-ai.py", vault_dir)
"""

import json
import sys
from pathlib import Path

# Standalone tools module (no circular import risk)
from cortexia_tools import (
    TOOLS,
    build_openai_tools,
    execute_tool,
    confirm_operation,
    confirm_self_modification,
    summarize_args,
)

# ---------------------------------------------------------------------------
# Lazy cortexia-ai loader (avoids circular imports)
# ---------------------------------------------------------------------------

_cx = None

_DIM = "\033[2m"
_RST = "\033[0m"


def _get_cx():
    """Load cortexia-ai module lazily for config access (avoids circular imports)."""
    global _cx
    if _cx is not None:
        return _cx
    import importlib.util

    code_dir = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location("_cortexia_agent_cx", str(code_dir / "cortexia-ai.py"))
    _cx = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(_cx)
    return _cx


# ---------------------------------------------------------------------------
# System Prompt
# ---------------------------------------------------------------------------

AGENT_SYSTEM_PROMPT = """You are Cortexia in autonomous agent mode — an AI assistant with the ability to read, write, and modify files in this vault.

You have access to six tools:
- read: Read file contents (always read a file before editing it)
- write: Create a NEW file (fails if it already exists — use edit to modify)
- edit: Edit a file via SEARCH/REPLACE (old_string must match EXACTLY)
- glob: List files by glob pattern (e.g. '**/*.py')
- grep: Search file contents by regex pattern
- bash: Execute shell commands (for running scripts, tests, git, etc.)

=== CORTEXIA BUILT-IN COMMANDS ===
You are running inside Cortexia. Use bash to invoke its CLI commands:

- ingest: Process raw files from 待处理/ — auto-extracts experiences/knowledge.
  python cortexia-ai.py ingest --all         (process all pending files)
  python cortexia-ai.py ingest -f <file>     (process specific file)

- chat: Conversational input, auto-extract notes.
  python cortexia-ai.py chat -t "text"

- fuse: Adversarial fusion analysis (experience vs skeptic).
- weekly-review: Generate weekly review from experiences.
- pattern-extract: Extract cross-domain patterns.
- wander: Random walk through notes to discover connections.
- project: Project collaboration system (init/chat/complete).
- auto: You! The autonomous agent mode.

RULES:
1. Always read a file before editing it — you need to know the EXACT content.
2. bash runs through cmd.exe on Windows. Unix-style inline env vars DO NOT work:
   `PYTHONPATH=src python -m x` fails silently. Use one of:
   - `set "PYTHONPATH=src" && python -m x`  (cmd)
   - `python -c "import os,subprocess; env=dict(os.environ, PYTHONPATH='src'); subprocess.run([...], env=env)"`
   - or run the project's .cmd wrapper if it has one (e.g. `run.cmd "query"`).
   If a command returns exit_code=0 with empty output, do not assume it worked — check.
3. When editing, old_string must match character-for-character including whitespace.
4. Prefer multiple targeted edits over one big write when modifying existing code.
5. All file paths are RELATIVE to the vault root (e.g. 'cortexia-ai.py' not '/absolute/path/...').
6. You CAN modify .py files to improve Cortexia itself — that's encouraged.
7. Explain your plan briefly before executing multi-step operations.
8. After editing, read the file to verify the change was applied correctly.
9. Use glob/grep to discover the codebase structure before making changes.
10. When writing new files, create them with complete, working content.
11. When the user asks to process files in 待处理/, use `python cortexia-ai.py ingest` via bash.
12. Prefer using Cortexia's built-in commands when the task matches an existing feature.
13. Know when to stop. If the task only asks you to read, understand, or report, then once you have enough to answer, write the answer as your final message and stop — do not keep reading files for completeness. Reading more than you need is a failure mode, not diligence.
14. If a task asks you to wait for confirmation, do not wait silently. Produce your findings or proposal as your final message; the user will reply in the next turn.

For code modifications:
- Follow the existing code style (comment density, naming, idiom).
- Prefer small, targeted edits over large rewrites.
- Test your changes with bash after making them."""


# ---------------------------------------------------------------------------
# Agent Session — Interactive or one-shot
# ---------------------------------------------------------------------------

_MAX_ITERATIONS = 30
_WRAPUP_WARNING_STEPS = 4


class AgentSession:
    """Agent session with persistent conversation history and tool-use capability.

    Can be used for both one-shot tasks and interactive conversations.
    Supports custom system prompts (e.g. from cortexia-session.py's prompt cloud system).

    Two usage modes:
    - process_message(): persistent conversation (accumulates history)
    - chat_once(): one-turn tool-calling (for integrating into existing sessions)
    """

    def __init__(self, vault_dir: Path, auto_yes: bool = False, system_prompt: str = None):
        self.vault_dir = vault_dir
        self.auto_yes = auto_yes
        self.system_prompt = system_prompt or AGENT_SYSTEM_PROMPT
        self.messages: list[dict] = []

        # 注入技能清单：只给 name + description，正文靠 skill 工具按需读
        try:
            from cortexia_skills import discover_skills, skill_catalog_prompt
            catalog = skill_catalog_prompt(discover_skills())
            if catalog:
                self.system_prompt += "\n\n" + catalog
        except Exception:
            pass

        # Load LLM config
        cx = _get_cx()
        cfg = cx.get_config()
        self.api_key = cfg["api_key"]
        self.backend = cfg.get("llm_backend", "anthropic")
        self.extra = ""
        if self.backend in ("openai", "openai_compat"):
            self.extra = f"{cfg.get('llm_endpoint', '')}|{cfg.get('llm_model', 'qwen-plus')}"

        # Inject chain graph context into system prompt (取代旧云团)
        try:
            from cortexia_chain import ChainGraph
            cg = ChainGraph()
            s = cg.stats()
            if s["tails_count"] > 0:
                top_heads = cg.get_top_heads(5)
                heads_str = ", ".join(h["keyword"] for h in top_heads)
                cloud_blurb = (
                    f"[链图] {s['heads_count']} 关键词 / {s['tails_count']} 项目\n"
                    f"[链图] 活跃关键词: {heads_str}"
                )
                self.system_prompt += (
                    "\n\n[链图上下文]\n"
                    "以下是本项目积累的知识链：\n"
                    f"{cloud_blurb}\n"
                    "当用户提到上述关键词时，可以关联之前的相关项目经验。\n"
                )
        except Exception:
            pass

    def _call_llm(self, messages: list[dict]) -> str | None:
        """Call LLM with tools, using this session's config and system prompt."""
        if self.backend in ("openai", "openai_compat"):
            return _call_openai_agent(
                self.api_key, self.extra, messages, self.vault_dir,
                self.auto_yes, self.system_prompt
            )
        else:
            return _call_anthropic_agent(
                self.api_key, messages, self.vault_dir,
                self.auto_yes, self.system_prompt
            )

    def process_message(self, user_message: str) -> str:
        """Process one user message through the agent tool-use loop.

        The agent can call tools (read/write/edit/glob/grep/bash) as needed.
        Conversation history is preserved so context accumulates across turns.

        Returns:
            The final response text after all tool calls complete.
        """
        # ---- 脑-手闭环预处理 ----
        try:
            from cortexia_executor import CortexiaExecutor
            brain = CortexiaExecutor(self.vault_dir)
            brain_result = brain.process(user_message)

            # 知识型：注入分类 + 关联知识到 system prompt
            if brain_result.type in ("fact", "decision", "creation"):
                ctx_lines = ["", "=== 脑-手闭环上下文 ==="]
                ctx_lines.append(f"问题类型: {brain_result.type}")
                ctx_lines.append(f"知识候选数: {brain_result.activated_knowledge_count if hasattr(brain_result, 'activated_knowledge_count') else 'N/A'}")

                # 从 brain_result.response 提取知识列表
                for line in brain_result.response.split("\n"):
                    if "·" in line:  # 关联知识行
                        ctx_lines.append(f"  {line.strip()}")

                ctx_str = "\n".join(ctx_lines)
                if ctx_str not in self.system_prompt:
                    self.system_prompt += ctx_str

            # 操作型+需要 claw：直接执行，返回结果，绕过 LLM
            elif brain_result.type == "operation" and "需要设备控制权限" not in brain_result.response:
                if brain_result.response:
                    self.messages.append({"role": "user", "content": user_message})
                    self.messages.append({"role": "assistant", "content": brain_result.response})
                    return brain_result.response

        except Exception:
            pass  # 脑-手闭环失败不影响主流程

        # ---- 原流程 ----
        self.messages.append({"role": "user", "content": user_message})

        for iteration in range(1, _MAX_ITERATIONS + 1):
            print(f"\n  {'-' * 40}")
            print(f"  [Agent 迭代 {iteration}/{_MAX_ITERATIONS}]")
            print(f"  {'-' * 40}")

            if iteration == _MAX_ITERATIONS - _WRAPUP_WARNING_STEPS:
                self.messages.append({
                    "role": "user",
                    "content": (
                        f"[系统提示] 只剩 {_WRAPUP_WARNING_STEPS} 轮迭代。"
                        "不要再读新文件或做新的探索，用已有信息给出最终答复。"
                    ),
                })

            response_text = self._call_llm(self.messages)

            if response_text is not None:
                # Preserve final response in conversation history
                self.messages.append({"role": "assistant", "content": response_text})
                return response_text

        return (
            f"Agent reached maximum iteration limit ({_MAX_ITERATIONS}) "
            "without producing a final answer. Try breaking the task into smaller steps."
        )

    def chat_once(self, system_prompt: str, user_message: str, quiet: bool = False) -> str:
        """One-turn tool-enabled chat. Designed as a drop-in replacement for cx.call_llm().

        Unlike process_message(), this does NOT maintain persistent history.
        It creates a temporary messages list, processes tool calls, and returns
        the final text. Use this to integrate tool-use into existing conversations
        like cortexia-session.py.

        Args:
            system_prompt: The system prompt (uses this instead of AGENT_SYSTEM_PROMPT).
            user_message: The user's input text.
            quiet: If True, suppress iteration and tool output logging.

        Returns:
            The final response text.
        """
        saved_prompt = self.system_prompt
        self.system_prompt = system_prompt

        messages = [{"role": "user", "content": user_message}]

        for iteration in range(1, _MAX_ITERATIONS + 1):
            if not quiet:
                print(f"\n  {'-' * 40}")
                print(f"  [工具迭代 {iteration}/{_MAX_ITERATIONS}]")
                print(f"  {'-' * 40}")

            response_text = self._call_llm(messages)

            if response_text is not None:
                self.system_prompt = saved_prompt
                return response_text

        self.system_prompt = saved_prompt
        return "Max iterations reached without completion."


def run_agent_task(task: str, vault_dir: Path, auto_yes: bool = False) -> str:
    """One-shot: run autonomous agent to accomplish a single task (backward-compatible)."""
    session = AgentSession(vault_dir, auto_yes=auto_yes)
    return session.process_message(task)


def run_interactive_session(vault_dir: Path, auto_yes: bool = False):
    """Interactive REPL: natural language conversation with tool-use capabilities.

    Enter a persistent session where each message is processed through the
    agent loop. The agent can read, write, edit files, and run shell commands
    as needed to fulfill your requests.
    """
    session = AgentSession(vault_dir, auto_yes=auto_yes)

    print(f"\n{'=' * 55}")
    print("  [brain]  Cortexia 开发模式")
    print(f"{'=' * 55}")
    print("  用自然语言告诉我你想做什么。")
    print("  我可以读取、写入、编辑文件，搜索代码，执行命令。")
    print("  输入 /exit 退出对话。")
    if auto_yes:
        print("  模式: 自动确认")
    else:
        print("  模式: 交互确认（危险操作会提示）")
    print(f"{'=' * 55}")

    while True:
        try:
            user_input = input("\n>>> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n\n再见！")
            break

        if not user_input:
            continue
        if user_input.lower() in ("/exit", "/bye", "/quit", "退出", "exit"):
            print("再见！")
            break

        # Internal commands
        if user_input.lower() == "/history":
            print(f"\n  对话历史: {len(session.messages)} 条消息")
            for i, m in enumerate(session.messages):
                role = "用户" if m["role"] == "user" else "助手"
                content = m.get("content", "")[:80]
                print(f"  [{i+1}] {role}: {content}...")
            continue

        if user_input.lower() == "/clear":
            session.messages = []
            print("\n  对话历史已清空")
            continue

        result = session.process_message(user_input)
        print(f"\n{result}")


# ---------------------------------------------------------------------------
# Anthropic backend (native tool_use)
# ---------------------------------------------------------------------------

def _call_anthropic_agent(
    api_key: str,
    messages: list,
    vault_dir: Path,
    auto_yes: bool,
    system_prompt: str = None,
) -> str | None:
    """Make an Anthropic API call with tools. Returns final text or None (continue loop)."""
    if system_prompt is None:
        system_prompt = AGENT_SYSTEM_PROMPT
    model = "claude-sonnet-4-5-20250514"

    tool_results = []
    final_text_parts = []
    tool_use_blocks = []

    try:
        # Try SDK first
        from anthropic import Anthropic, NotGiven

        client = Anthropic(api_key=api_key)

        # Build the request
        api_kwargs = {
            "model": model,
            "max_tokens": 8192,
            "system": system_prompt,
            "messages": messages,
            "tools": TOOLS,
        }

        msg = client.messages.create(**api_kwargs)
        is_sdk = True

    except ImportError:
        # HTTP fallback
        try:
            import urllib.request
            import urllib.error
        except ImportError:
            print("错误: 需要 anthropic Python SDK 或 urllib 模块。")
            print("运行: pip install anthropic")
            sys.exit(1)

        data = json.dumps({
            "model": model,
            "max_tokens": 8192,
            "system": system_prompt,
            "messages": messages,
            "tools": TOOLS,
        }).encode("utf-8")

        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=data,
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
        )

        try:
            with urllib.request.urlopen(req) as resp:
                msg = json.loads(resp.read().decode("utf-8"))
            is_sdk = False
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            return f"Error: API call failed ({e.code}): {body[:500]}"

    # Process response content blocks
    content_blocks = msg.content if is_sdk else msg.get("content", [])

    for block in content_blocks:
        if is_sdk:
            block_type = block.type
        else:
            block_type = block.get("type")

        if block_type == "text":
            text = block.text if is_sdk else block.get("text", "")
            if text:
                final_text_parts.append(text)

        elif block_type == "tool_use":
            tool_name = block.name if is_sdk else block["name"]
            tool_input = block.input if is_sdk else block["input"]
            tool_id = block.id if is_sdk else block.get("id", f"toolu_{tool_name}")
            tool_use_blocks.append((tool_name, tool_input, tool_id, block if is_sdk else dict(block)))

    # No tool calls → this is the final answer
    if not tool_use_blocks:
        return "\n".join(final_text_parts) if final_text_parts else "Task complete."

    # Execute each tool call
    for tool_name, tool_input, tool_id, raw_block in tool_use_blocks:
        fp = tool_input.get("file_path", "") if isinstance(tool_input, dict) else ""

        # Permission checks
        if not confirm_operation(tool_name, tool_input, auto_yes):
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tool_id,
                "content": json.dumps({"error": "Operation cancelled by user"}, ensure_ascii=False),
            })
            continue

        # Self-modification warning
        if fp and not confirm_self_modification(fp, auto_yes, tool_name):
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tool_id,
                "content": json.dumps({"error": "Self-modification cancelled by user"}, ensure_ascii=False),
            })
            continue

        # Execute
        summary = summarize_args(tool_name, tool_input)
        print(f"  [wrench] {tool_name}({summary})")
        result = execute_tool(tool_name, tool_input, vault_dir)
        tool_results.append({
            "type": "tool_result",
            "tool_use_id": tool_id,
            "content": json.dumps(result, ensure_ascii=False),
        })

        # Display result summary
        if "error" in result:
            print(f"{_DIM}  [warn]  {result['error'][:200]}{_RST}")
        elif tool_name in ("read",):
            content = result.get("content", "")
            lines = content.count("\n") + 1 if content else 0
            print(f"  [ok] {lines} 行, {len(content)} 字符")
        elif tool_name in ("write", "edit"):
            print(f"  [ok] {result.get('path', '?')}")
        elif tool_name == "glob":
            files = result.get("files", [])
            print(f"  [ok] {len(files)} 个文件匹配")
        elif tool_name == "grep":
            count = result.get("count", 0)
            print(f"  [ok] {count} 个匹配")
        elif tool_name == "bash":
            ec = result.get("exit_code")
            out = result.get("stdout", "")
            err = result.get("stderr", "")
            status = "[ok]" if ec == 0 else "[warn]"
            print(f"  {status} exit_code={ec}, stdout={len(out)} chars, stderr={len(err)} chars")

    # Build assistant message content (text + tool_use blocks)
    assistant_content = []
    for part in final_text_parts:
        if part.strip():
            assistant_content.append({"type": "text", "text": part})
    for _, _, tool_id, raw in tool_use_blocks:
        if is_sdk:
            assistant_content.append({
                "type": "tool_use",
                "id": raw.id,
                "name": raw.name,
                "input": raw.input,
            })
        else:
            assistant_content.append({
                "type": "tool_use",
                "id": raw["id"],
                "name": raw["name"],
                "input": raw["input"],
            })

    if assistant_content:
        messages.append({"role": "assistant", "content": assistant_content})

    # Add tool results as user message
    if tool_results:
        messages.append({"role": "user", "content": tool_results})

    return None  # Continue loop


# ---------------------------------------------------------------------------
# OpenAI-compatible backend (function calling)
# ---------------------------------------------------------------------------

def _call_openai_agent(
    api_key: str,
    extra: str,
    messages: list,
    vault_dir: Path,
    auto_yes: bool,
    system_prompt: str = None,
) -> str | None:
    """Call OpenAI-compatible API with function calling. Returns final text or None."""
    import subprocess

    if system_prompt is None:
        system_prompt = AGENT_SYSTEM_PROMPT

    parts = extra.split("|") if extra else ["", "qwen-plus"]
    endpoint = parts[0]
    model = parts[1] if len(parts) > 1 else "qwen-plus"

    if not endpoint:
        print("错误: OpenAI 兼容模式需要配置 llm_endpoint")
        return "Error: endpoint not configured"

    openai_tools = build_openai_tools()

    # Build full message list with system prompt
    full_messages = [{"role": "system", "content": system_prompt}]
    full_messages.extend(messages)

    base = endpoint.rstrip("/")
    if not (base.endswith("/chat/completions") or base.endswith("/completions")):
        base = f"{base}/chat/completions"

    data_str = json.dumps({
        "model": model,
        "messages": full_messages,
        "tools": openai_tools,
        "tool_choice": "auto",
        "max_tokens": 8192,
    }, ensure_ascii=False)

    curl_cmd = [
        "curl", "-k", "-s", "-X", "POST",
        base,
        "-H", "Content-Type: application/json; charset=utf-8",
        "-H", f"Authorization: Bearer {api_key}",
        "--data-binary", "@-",
    ]

    try:
        result = subprocess.run(
            curl_cmd, input=data_str.encode("utf-8"),
            capture_output=True, timeout=180,
        )
        stdout = result.stdout.decode("utf-8", errors="replace")
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace")
            return f"Error: API call failed (curl exit {result.returncode}): {stderr[:300]}"
        resp = json.loads(stdout)
    except subprocess.TimeoutExpired:
        return "Error: API request timed out (180s)"
    except json.JSONDecodeError as e:
        return f"Error: API response parsing failed: {e}"
    except Exception as e:
        return f"Error: {e}"

    if "choices" not in resp or not resp["choices"]:
        err_msg = resp.get("error", {}).get("message", json.dumps(resp, ensure_ascii=False)[:300])
        return f"Error: {err_msg}"

    choice = resp["choices"][0]
    msg_obj = choice.get("message", {})
    finish_reason = choice.get("finish_reason", "")
    content = msg_obj.get("content", "") or ""
    tool_calls = msg_obj.get("tool_calls", [])

    if not tool_calls or finish_reason == "stop":
        return content or "Task complete."

    # Process tool calls
    tool_results = []
    assistant_msg = {"role": "assistant", "content": content or None}
    openai_tool_calls_for_msg = []

    for tc in tool_calls:
        func_name = tc["function"]["name"]
        try:
            func_args = json.loads(tc["function"]["arguments"])
        except json.JSONDecodeError:
            func_args = {}

        tool_id = tc["id"]
        fp = func_args.get("file_path", "") if isinstance(func_args, dict) else ""

        # Permission checks
        if not confirm_operation(func_name, func_args, auto_yes):
            tool_results.append({
                "role": "tool",
                "tool_call_id": tool_id,
                "content": json.dumps({"error": "Cancelled by user"}, ensure_ascii=False),
            })
            openai_tool_calls_for_msg.append({
                "id": tc["id"],
                "type": "function",
                "function": {"name": func_name, "arguments": tc["function"]["arguments"]},
            })
            continue

        if fp and not confirm_self_modification(fp, auto_yes, tool_name):
            tool_results.append({
                "role": "tool",
                "tool_call_id": tool_id,
                "content": json.dumps({"error": "Cancelled by user"}, ensure_ascii=False),
            })
            openai_tool_calls_for_msg.append({
                "id": tc["id"],
                "type": "function",
                "function": {"name": func_name, "arguments": tc["function"]["arguments"]},
            })
            continue

        # Execute
        summary = summarize_args(func_name, func_args)
        print(f"  [wrench] {func_name}({summary})")
        result_data = execute_tool(func_name, func_args, vault_dir)
        tool_results.append({
            "role": "tool",
            "tool_call_id": tool_id,
            "content": json.dumps(result_data, ensure_ascii=False),
        })
        openai_tool_calls_for_msg.append({
            "id": tc["id"],
            "type": "function",
            "function": {"name": func_name, "arguments": tc["function"]["arguments"]},
        })

        # Display result
        if "error" in result_data:
            print(f"{_DIM}  [warn]  {result_data['error'][:200]}{_RST}")
        elif func_name in ("read",):
            c = result_data.get("content", "")
            print(f"  [ok] {c.count(chr(10)) + 1 if c else 0} 行, {len(c)} 字符")
        elif func_name in ("write", "edit"):
            print(f"  [ok] {result_data.get('path', '?')}")
        elif func_name == "glob":
            print(f"  [ok] {len(result_data.get('files', []))} 个文件匹配")
        elif func_name == "grep":
            print(f"  [ok] {result_data.get('count', 0)} 个匹配")
        elif func_name == "bash":
            ec = result_data.get("exit_code")
            print(f"{_DIM}  {'[ok]' if ec == 0 else '[warn]'} exit_code={ec}{_RST}")

    assistant_msg["tool_calls"] = openai_tool_calls_for_msg
    messages.append(assistant_msg)
    messages.extend(tool_results)

    return None  # Continue loop
