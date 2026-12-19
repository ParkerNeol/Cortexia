#!/usr/bin/env python3
"""cortexia-tools — Tool definitions and execution functions for Cortexia Agent.

Defines six tools (read, write, edit, glob, grep, bash) with JSON Schemas
compatible with both Anthropic tool_use and OpenAI function-calling APIs,
along with path validation and permission helpers.

Usage:
    from cortexia_tools import TOOLS, execute_tool, validate_tool_path
    result = execute_tool("read", {"file_path": "README.md"}, vault_dir)
"""

import json
import os
import re
import subprocess
from pathlib import Path


# ---------------------------------------------------------------------------
# Tool Schema Definitions (Anthropic tool_use format)
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "name": "skill",
        "description": "Load the full instructions for a skill. Call it before acting on a task that names or clearly matches a skill in the available skills list.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "The exact skill name from the available skills list."
                }
            },
            "required": ["name"]
        }
    },
    {
        "name": "read",
        "description": "Read the contents of a file. Returns the full file content as text. Supports .md, .txt, .py and other text files.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path relative to vault directory, e.g. 'cortexia-ai.py' or '知识/python/basics.md'"
                }
            },
            "required": ["file_path"]
        }
    },
    {
        "name": "write",
        "description": "Create a new file with the given content. FAILS if the file already exists — use edit to modify existing files.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path relative to vault directory"
                },
                "content": {
                    "type": "string",
                    "description": "Full file content to write"
                }
            },
            "required": ["file_path", "content"]
        }
    },
    {
        "name": "edit",
        "description": "Edit a file by replacing an EXACT string match. old_string must match the file content character-for-character including whitespace and indentation. Use read() first to see the exact content.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path relative to vault directory"
                },
                "old_string": {
                    "type": "string",
                    "description": "The exact existing text to replace (whitespace-sensitive, must match exactly)"
                },
                "new_string": {
                    "type": "string",
                    "description": "The replacement text"
                }
            },
            "required": ["file_path", "old_string", "new_string"]
        }
    },
    {
        "name": "glob",
        "description": "List files matching a glob pattern. Searches recursively from vault root. Only returns files (not directories).",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Glob pattern, e.g. '**/*.md', '知识/**/*.py', '元笔记/**/*'"
                }
            },
            "required": ["pattern"]
        }
    },
    {
        "name": "grep",
        "description": "Search file contents with a regex pattern. Returns matching lines with line numbers and context.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Regex pattern to search for"
                },
                "glob": {
                    "type": "string",
                    "description": "Optional file filter glob, e.g. '**/*.py' (default: all files)"
                }
            },
            "required": ["pattern"]
        }
    },
    {
        "name": "bash",
        "description": "Execute a shell command in the vault directory. Use for running scripts, tests, git operations, or Python commands.",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The shell command to execute"
                },
                "description": {
                    "type": "string",
                    "description": "Brief explanation of why this command is needed and what it does"
                }
            },
            "required": ["command", "description"]
        }
    },
    {
        "name": "search_vault",
        "description": "Search the knowledge vault for notes matching a query. Finds relevant knowledge notes by keyword relevance. Returns titles, types, confidence scores.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query (natural language)"
                },
                "max_results": {
                    "type": "number",
                    "description": "Maximum results to return (default: 5)"
                },
                "type_filter": {
                    "type": "string",
                    "description": "Optional: filter by note type (知识/经验/创新/准知识/全部)"
                }
            },
            "required": ["query"]
        }
    },
    {
        "name": "search_experience",
        "description": "Search experience notes for patterns matching a task. Finds relevant past experiences by task structure similarity. Returns experience titles, confidence, and activation count.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_description": {
                    "type": "string",
                    "description": "Task description to match against past experiences"
                },
                "max_results": {
                    "type": "number",
                    "description": "Maximum results to return (default: 5)"
                }
            },
            "required": ["task_description"]
        }
    },
    {
        "name": "read_cloud",
        "description": "List knowledge domains — the thematic folders under 知识/准知识, with note counts. Use to see what topics the vault covers.",
        "input_schema": {
            "type": "object",
            "properties": {
                "cloud_name": {
                    "type": "string",
                    "description": "Optional: name of specific cloud to inspect. Empty to list all clouds."
                }
            },
            "required": []
        }
    },
    {
        "name": "web_search",
        "description": "Search the web for current information. Use when the user asks about recent events, news, or topics where up-to-date information matters. Returns titles, snippets, and URLs.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query"
                },
                "max_results": {
                    "type": "number",
                    "description": "Maximum results to return (default: 5)"
                }
            },
            "required": ["query"]
        }
    },
    {
        "name": "web_fetch",
        "description": "Fetch the content of a URL and return it as markdown text. Use when the user wants to read a specific webpage, article, or online resource.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "URL to fetch content from"
                },
                "prompt": {
                    "type": "string",
                    "description": "Optional prompt to answer against the fetched content"
                }
            },
            "required": ["url"]
        }
    },
    {
        "name": "mcp_call",
        "description": "Call a tool on a connected MCP (Model Context Protocol) server. Use to interact with external services like GitHub, databases, file systems, and other MCP-compatible tools. Use mcp_list first to see available tools.",
        "input_schema": {
            "type": "object",
            "properties": {
                "server": {
                    "type": "string",
                    "description": "MCP server name (e.g. 'github', 'filesystem')"
                },
                "tool_name": {
                    "type": "string",
                    "description": "The name of the tool to call on the server"
                },
                "arguments": {
                    "type": "object",
                    "description": "Tool arguments as key-value pairs"
                }
            },
            "required": ["server", "tool_name"]
        }
    },
    {
        "name": "mcp_list",
        "description": "List all available MCP servers and their tools. Use this first to discover what MCP tools are available.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "search_academic",
        "description": "Search academic papers from arXiv and Semantic Scholar. Use for finding research papers, literature review, or staying current with latest research. Returns paper titles, authors, abstracts, URLs, and citation counts.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query (e.g. 'low rank adaptation', 'transformer attention')"
                },
                "max_results": {
                    "type": "number",
                    "description": "Maximum results to return (default: 10)"
                },
                "source": {
                    "type": "string",
                    "description": "Source to search: 'all' (arXiv+S2), 'arxiv', 's2' (default: 'all')"
                }
            },
            "required": ["query"]
        }
    },
    {
        "name": "fetch_paper",
        "description": "Get detailed information about a research paper by arXiv ID. Returns abstract, authors, citations, references, TLDR, and venue information. Use when user wants deep details about a specific paper.",
        "input_schema": {
            "type": "object",
            "properties": {
                "arxiv_id": {
                    "type": "string",
                    "description": "arXiv ID of the paper (e.g. '2106.09685', '2305.14314')"
                }
            },
            "required": ["arxiv_id"]
        }
    },
    {
        "name": "graph_add_edge",
        "description": "Add a typed relationship between two entities in the knowledge graph. Use to record citations, concept usage, method implementations, and other structured relationships between research entities.",
        "input_schema": {
            "type": "object",
            "properties": {
                "from_id": {
                    "type": "string",
                    "description": "Source entity ID, e.g. 'papers/attention', 'concepts/transformer'"
                },
                "to_id": {
                    "type": "string",
                    "description": "Target entity ID"
                },
                "edge_type": {
                    "type": "string",
                    "description": "Relationship type: cites, introduces_concept, uses_concept, extends_concept, proposes_method, related_to, supports, contradicts, inspired_by"
                },
                "confidence": {
                    "type": "string",
                    "description": "Confidence level: high, medium, low (default: medium)"
                }
            },
            "required": ["from_id", "to_id", "edge_type"]
        }
    },
    {
        "name": "graph_query",
        "description": "Query the knowledge graph to find relationships between entities. Can list neighbors (BFS traversal), find paths between nodes, or get graph statistics. Use for understanding how entities connect.",
        "input_schema": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "description": "Query mode: 'neighbors' (list connected entities), 'path' (find path between two), 'stats' (graph statistics)"
                },
                "node_id": {
                    "type": "string",
                    "description": "Center node for neighbors mode, e.g. 'papers/attention'"
                },
                "target_id": {
                    "type": "string",
                    "description": "Target node for path mode"
                },
                "depth": {
                    "type": "number",
                    "description": "BFS traversal depth for neighbors mode (default: 1)"
                },
                "direction": {
                    "type": "string",
                    "description": "Traversal direction: 'both', 'outgoing', 'incoming' (default: 'both')"
                }
            },
            "required": ["mode"]
        }
    },
    {
        "name": "graph_context",
        "description": "Compile structured context from the knowledge graph for a research entity. Returns entity metadata plus connected entities with relationship descriptions. Use when you need a comprehensive picture of how an entity fits into the research landscape.",
        "input_schema": {
            "type": "object",
            "properties": {
                "entity_id": {
                    "type": "string",
                    "description": "Entity ID, e.g. 'papers/attention', 'concepts/self-attention'"
                },
                "max_chars": {
                    "type": "number",
                    "description": "Maximum characters for the compiled context (default: 4000)"
                }
            },
            "required": ["entity_id"]
        }
    },
    {
        "name": "review",
        "description": "Cross-model review using a second LLM. Use for code review, research idea evaluation, paper critique, or any task needing an independent second opinion. Requires LLM_API_KEY, LLM_BASE_URL, LLM_MODEL in .env.",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "The content or question to review"
                },
                "mode": {
                    "type": "string",
                    "description": "Review mode: 'general' (free review), 'code' (code review), 'idea' (research idea), 'adversarial' (adversarial questioning), 'self_check' (self-check content)"
                },
                "context": {
                    "type": "string",
                    "description": "Optional context or system prompt"
                }
            },
            "required": ["prompt"]
        }
    },
    {
        "name": "review_config",
        "description": "Check if the cross-model review system is configured. Returns API status, model name, and availability. Run this first if review tool fails.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "ingest_paper",
        "description": "Ingest a research paper into the knowledge base. Accepts arXiv URL, arXiv ID, or local PDF path. Automatically fetches metadata (title, authors, abstract, citations) from arXiv and Semantic Scholar, extracts text from PDF, creates a structured note in 知识/papers/, and adds the paper to the knowledge graph. Use for adding academic papers to your research library.",
        "input_schema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "arXiv URL (e.g. https://arxiv.org/abs/2605.31468), arXiv ID (e.g. '2605.31468'), or local PDF path"
                },
                "download_pdf": {
                    "type": "boolean",
                    "description": "Whether to download the PDF (default: true)"
                },
                "extract_text": {
                    "type": "boolean",
                    "description": "Whether to extract text from PDF (default: true)"
                }
            },
            "required": ["source"]
        }
    },
    {
        "name": "check_novelty",
        "description": "Check the novelty of a research idea using multi-source verification. Searches academic papers (arXiv+S2), the local knowledge base, and the web for related work, then uses a second LLM for independent novelty assessment. Returns a novelty score (1-10), related work list, overlap analysis, and improvement suggestions. Use before starting a new research direction to avoid reinventing existing work.",
        "input_schema": {
            "type": "object",
            "properties": {
                "idea": {
                    "type": "string",
                    "description": "Description of the research idea to evaluate"
                },
                "domain": {
                    "type": "string",
                    "description": "Research domain for focused search (optional, e.g. 'machine learning', 'quantum computing')"
                }
            },
            "required": ["idea"]
        }
    }
]


# ---------------------------------------------------------------------------
# OpenAI-compatible tool format conversion
# ---------------------------------------------------------------------------

def build_openai_tools() -> list[dict]:
    """Wrap Anthropic-format tool schemas into OpenAI function-calling format."""
    result = []
    for t in TOOLS:
        result.append({
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            }
        })
    return result


# ---------------------------------------------------------------------------
# Path safety
# ---------------------------------------------------------------------------

def validate_tool_path(file_path: str, vault_dir: Path, allowed_extra: list[Path] = None) -> tuple:
    """Check if a file path is within the vault directory or an explicitly allowed directory.

    Returns (is_valid: bool, resolved_or_error: str).
    """
    if not file_path or not file_path.strip():
        return False, "Path is empty."

    # Normalize path separators
    normalized = file_path.replace("\\", "/")

    full = (vault_dir / normalized).resolve()
    allowed = [vault_dir.resolve()]
    if allowed_extra:
        allowed.extend(p.resolve() for p in allowed_extra)

    for base in allowed:
        try:
            full.relative_to(base)
            return True, str(full)
        except ValueError:
            continue

    return False, f"Access denied: '{file_path}' resolves outside the vault directory. All paths must be within '{vault_dir}'."


def get_danger_level(tool_name: str) -> int:
    """Return danger level: 0=safe, 1=new-file, 2=edit-modify, 3=shell-exec."""
    return {
        "read": 0,
        "glob": 0,
        "grep": 0,
        "write": 1,
        "edit": 2,
        "bash": 3,
        "search_vault": 0,
        "search_experience": 0,
        "read_cloud": 0,
        "web_search": 0,
        "web_fetch": 0,
        "mcp_call": 1,
        "mcp_list": 0,
        "search_academic": 0,
        "fetch_paper": 0,
        "graph_add_edge": 1,
        "graph_query": 0,
        "graph_context": 0,
        "review": 0,
        "review_config": 0,
    }.get(tool_name, 0)


def _timed_input(prompt: str, default: str = "y", timeout: int = 5) -> str:
    """非阻塞 input：等待 timeout 秒，无输入则返回默认值。"""
    import time, sys as _sys

    _sys.stdout.write(prompt)
    _sys.stdout.flush()

    if _sys.platform == "win32":
        try:
            import msvcrt as _m
            deadline = time.time() + timeout
            answer = []
            while time.time() < deadline:
                if _m.kbhit():
                    ch = _m.getch()
                    if ch in (b"\r", b"\n"):
                        _sys.stdout.write("\n")
                        _sys.stdout.flush()
                        return b"".join(answer).decode("utf-8", errors="replace").strip().lower() or default
                    elif ch == b"\x08":  # backspace
                        if answer:
                            answer.pop()
                    else:
                        answer.append(ch)
                        _sys.stdout.write(ch.decode("utf-8", errors="replace"))
                        _sys.stdout.flush()
                time.sleep(0.05)
            _sys.stdout.write(f"  (y, {timeout}s 超时)\n")
            _sys.stdout.flush()
            return default
        except Exception:
            pass  # fallback to regular input below
        # fallback for non-console or piped stdin
        import sys as _sys2
        return _sys2.stdin.readline().strip().lower() or default
    else:
        # Unix: select.select on stdin
        import select as _sel
        import time as _time
        deadline = _time.time() + timeout
        inputs = []
        while _time.time() < deadline:
            remaining = max(0, deadline - _time.time())
            ready, _, _ = _sel.select([_sys.stdin], [], [], remaining)
            if ready:
                ch = _sys.stdin.read(1)
                if ch in ("\n", "\r"):
                    _sys.stdout.write("\n")
                    _sys.stdout.flush()
                    return "".join(inputs).strip().lower() or default
                inputs.append(ch)
                _sys.stdout.write(ch)
                _sys.stdout.flush()
        _sys.stdout.write(f"  (y, {timeout}s 超时)\n")
        _sys.stdout.flush()
        return default


def confirm_operation(tool_name: str, args: dict, auto_yes: bool = False) -> bool:
    """Prompt user for operation confirmation based on danger level.

    Returns True if operation is allowed.
    """
    level = get_danger_level(tool_name)
    if level == 0:
        return True  # read/glob/grep: no confirmation needed

    # Build a clear one-line description
    if tool_name == "write":
        fp = args.get("file_path", "?")
        content = args.get("content", "")
        desc = f"[写文件] write {fp} ({len(content)} chars)"
    elif tool_name == "edit":
        fp = args.get("file_path", "?")
        old = args.get("old_string", "")
        desc = f"[改文件] edit {fp} (替换 {len(old)} 字符)"
    elif tool_name == "bash":
        cmd = args.get("command", "?")[:100]
        desc = f"[Shell] bash: {cmd}"
    else:
        desc = f"[{tool_name}] {json.dumps(args, ensure_ascii=False)[:100]}"

    # Level 3 (bash): always prompt unless auto_yes is explicitly set
    if level >= 3 and not auto_yes:
        print(f"{_DIM}  {desc}{_RST}")
        ans = _timed_input(f"{_DIM}  确认执行? [y/N]: {_RST}", default="y", timeout=5)
        return ans == "y"

    # Level 1-2: skip in auto_yes mode
    if auto_yes:
        print(f"  {desc}")
        return True

    print(f"  {desc}")
    ans = _timed_input("  确认? [y/N]: ", default="y", timeout=5)
    return ans == "y"


def confirm_self_modification(file_path: str, auto_yes: bool = False,
                              tool_name: str = "") -> bool:
    """Special confirmation for modifying .py files (self-update).

    只对写类工具生效：read/glob/grep 读 .py 不该被拦，否则 agent 连看代码都要确认。
    """
    if not file_path.endswith(".py"):
        return True
    if tool_name and tool_name not in ("write", "edit"):
        return True
    if auto_yes:
        print(f"  [!] 自修改: {file_path}")
        return True
    ans = _timed_input(f"  [自修改警告] 正在修改代码文件: {file_path}\n  确认? [y/N]: ", default="n", timeout=10)
    return ans == "y"


# ---------------------------------------------------------------------------
# Tool execution functions
# ---------------------------------------------------------------------------

def tool_read(args: dict, vault_dir: Path) -> dict:
    """Read file content. Supports .md, .txt, .py and other text files."""
    file_path = args.get("file_path", "")
    valid, resolved = validate_tool_path(file_path, vault_dir)
    if not valid:
        return {"error": resolved}

    full = Path(resolved)
    if not full.exists():
        return {"error": f"File not found: {file_path}"}
    if not full.is_file():
        return {"error": f"Not a file: {file_path}"}

    # Check file size — warn if > 512KB
    size = full.stat().st_size
    if size > 512 * 1024:
        return {"error": f"File too large ({size / 1024:.0f} KB). Maximum supported: 512 KB."}

    try:
        text = full.read_text(encoding="utf-8", errors="replace")
        return {"content": text, "path": file_path, "size": size}
    except Exception as e:
        return {"error": f"Read failed: {e}"}


def tool_write(args: dict, vault_dir: Path) -> dict:
    """Create a new file with given content. Fails if file already exists."""
    file_path = args.get("file_path", "")
    content = args.get("content", "")
    valid, resolved = validate_tool_path(file_path, vault_dir)
    if not valid:
        return {"error": resolved}

    full = Path(resolved)
    if full.exists():
        return {"error": f"File already exists: {file_path}. Use edit to modify it, or delete it first."}

    try:
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
        return {"success": True, "path": file_path, "size": len(content)}
    except Exception as e:
        return {"error": f"Write failed: {e}"}


def tool_edit(args: dict, vault_dir: Path) -> dict:
    """Edit a file by SEARCH/REPLACE. old_string must match exactly and uniquely."""
    file_path = args.get("file_path", "")
    old_string = args.get("old_string", "")
    new_string = args.get("new_string", "")
    valid, resolved = validate_tool_path(file_path, vault_dir)
    if not valid:
        return {"error": resolved}

    full = Path(resolved)
    if not full.exists():
        return {"error": f"File not found: {file_path}"}
    if not full.is_file():
        return {"error": f"Not a file: {file_path}"}

    try:
        text = full.read_text(encoding="utf-8")
    except Exception as e:
        return {"error": f"Read failed: {e}"}

    if old_string not in text:
        # Provide helpful context — show what's near the expected location
        lines = text.split("\n")
        return {
            "error": "old_string not found in file. It must match the EXACT existing content including whitespace and indentation.",
            "hint": "Use the 'read' tool to see the exact file content first, then copy the precise text you want to replace.",
            "file_line_count": len(lines)
        }

    count = text.count(old_string)
    if count > 1:
        return {
            "error": f"old_string appears {count} times in the file. Make the match more specific so it's unique.",
            "occurrences": count
        }

    try:
        new_text = text.replace(old_string, new_string, 1)
        full.write_text(new_text, encoding="utf-8")
        return {"success": True, "path": file_path}
    except Exception as e:
        return {"error": f"Write failed: {e}"}


def tool_glob(args: dict, vault_dir: Path) -> dict:
    """List files matching a glob pattern."""
    pattern = args.get("pattern", "")
    if not pattern:
        return {"error": "Pattern is required."}

    try:
        files = sorted(vault_dir.glob(pattern))
        paths = [str(f.relative_to(vault_dir)) for f in files if f.is_file()]
        return {"files": paths[:500], "total": len(paths), "truncated": len(paths) > 500}
    except Exception as e:
        return {"error": f"Glob failed: {e}"}


def tool_grep(args: dict, vault_dir: Path) -> dict:
    """Search file contents with a regex pattern."""
    pattern = args.get("pattern", "")
    glob_pat = args.get("glob", "**/*")

    if not pattern:
        return {"error": "Pattern is required."}

    try:
        regex = re.compile(pattern, re.MULTILINE | re.DOTALL)
    except re.error as e:
        return {"error": f"Invalid regex: {e}"}

    results = []
    try:
        for f in vault_dir.glob(glob_pat):
            if not f.is_file():
                continue
            # Skip binary files by checking first 8KB
            try:
                text = f.read_text(encoding="utf-8", errors="strict")
            except (UnicodeDecodeError, UnicodeError):
                continue
            except Exception:
                continue

            for m in regex.finditer(text):
                line_num = text[:m.start()].count("\n") + 1
                # Extract surrounding context (same line)
                line_start = text.rfind("\n", 0, m.start()) + 1
                line_end = text.find("\n", m.end())
                if line_end == -1:
                    line_end = len(text)
                line_content = text[line_start:line_end]

                results.append({
                    "file": str(f.relative_to(vault_dir)),
                    "line": line_num,
                    "match": line_content[:300]
                })
                if len(results) >= 200:
                    break
            if len(results) >= 200:
                break
    except Exception as e:
        return {"error": f"Grep search failed: {e}"}

    return {"results": results, "count": len(results)}


_DIM = "\033[2m"
_RST = "\033[0m"

def _materialize_multiline(command: str, vault_dir: Path) -> tuple[str, Path | None]:
    """把多行命令落成临时脚本再执行。

    cmd.exe 对 `python -c "多行代码"` 的引号解析不可靠，换行会被截断，
    结果是 exit_code=0 + 空输出，模型看不懂就一直重试。落成文件就没这问题。
    返回 (要执行的命令, 临时文件路径或 None)。
    """
    if "\n" not in command.strip():
        return command, None

    import tempfile
    import uuid

    tmpdir = Path(tempfile.gettempdir()) / "cortexia_cmd"
    tmpdir.mkdir(parents=True, exist_ok=True)
    stem = f"cmd_{uuid.uuid4().hex[:8]}"

    # 形如 python -c "..." / python -X utf8 -c "..." 的，提取代码体写成 .py
    m = re.match(r'^\s*(python[^\s]*)\s+(.*?)-c\s+["\'](.*)["\']\s*$',
                 command, re.S)
    if m:
        py_exe, flags, code = m.group(1), m.group(2).strip(), m.group(3)
        script = tmpdir / f"{stem}.py"
        script.write_text(code, encoding="utf-8")
        # 去掉已有的 -X utf8，统一在末尾加一次
        flags = re.sub(r'-X\s+utf8\s*', '', flags).strip()
        flag_str = f"{flags} " if flags else ""
        return f'{py_exe} {flag_str}-X utf8 "{script}"', script

    # 其余多行命令：写成 .cmd 批处理
    script = tmpdir / f"{stem}.cmd"
    script.write_text("@echo off\r\n" + command.replace("\n", "\r\n"), encoding="utf-8")
    return f'"{script}"', script


def tool_bash(args: dict, vault_dir: Path) -> dict:
    """Execute a shell command with dual timeout: absolute max + idle timeout."""
    command = args.get("command", "")
    if not command:
        return {"error": "Command is required."}

    command, _tmp_script = _materialize_multiline(command, vault_dir)

    _MAX_TIMEOUT = 1800   # 硬上限 30 分钟
    _IDLE_TIMEOUT = 180   # 连续 3 分钟无输出 → 判定卡死

    try:
        print(f"{_DIM}  [bash] 正在执行（最长 {_MAX_TIMEOUT}s，空闲超时 {_IDLE_TIMEOUT}s）...{_RST}")
        import time as _time
        import threading as _thr
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        proc = subprocess.Popen(
            command, shell=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(vault_dir), env=env, bufsize=0,
        )
        stdout_lines = []
        stderr_lines = []
        _done = [False]
        _last_activity = [_time.time()]  # 最后输出时间戳

        def _reader(pipe, lines, label):
            """读取管道并实时打印，直到 EOF 或 超时终止。"""
            for raw in iter(pipe.readline, b''):
                if _done[0]:
                    break
                decoded = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if decoded:
                    _last_activity[0] = _time.time()
                    if label == "err":
                        print(f"  {_DIM}{decoded}{_RST}")
                    else:
                        print(f"  {decoded}")
                    lines.append(decoded)

        t_out = _thr.Thread(target=_reader, args=(proc.stdout, stdout_lines, "out"), daemon=True)
        t_err = _thr.Thread(target=_reader, args=(proc.stderr, stderr_lines, "err"), daemon=True)
        t_out.start()
        t_err.start()

        # 轮询：同时检查绝对超时和空闲超时
        _start = _time.time()
        while True:
            try:
                proc.wait(timeout=1)
                # 进程正常退出
                break
            except subprocess.TimeoutExpired:
                pass
            _elapsed = _time.time() - _start
            _idle = _time.time() - _last_activity[0]
            if _elapsed >= _MAX_TIMEOUT:
                _done[0] = True
                proc.kill()
                return {"error": f"命令执行超过 {_MAX_TIMEOUT} 秒（硬上限），已自动终止。"}
            if _idle >= _IDLE_TIMEOUT:
                _done[0] = True
                proc.kill()
                return {"error": f"命令已连续 {_IDLE_TIMEOUT} 秒无输出（可能卡死），已自动终止。"}

        _done[0] = True  # 通知 reader 线程退出
        t_out.join(timeout=3)
        t_err.join(timeout=3)

        stdout = "\n".join(stdout_lines)
        stderr = "\n".join(stderr_lines)
        return {"stdout": stdout[-8000:], "stderr": stderr[-4000:], "exit_code": proc.returncode}

    except FileNotFoundError:
        return {"error": f"Command not found. Shell may not support this command."}
    except Exception as e:
        return {"error": f"Bash execution failed: {e}"}


# ---------------------------------------------------------------------------
# Knowledge vault tools (cortexia_note_search)
# ---------------------------------------------------------------------------

def _get_cx_engine(vault_dir: Path):
    """Lazy-load the note searcher (replaces the old cloud retrieval engine)."""
    try:
        from cortexia_note_search import get_searcher
        return get_searcher(vault_dir)
    except Exception:
        return None


def tool_search_vault(args: dict, vault_dir: Path) -> dict:
    """Search knowledge vault for notes matching a query."""
    query = args.get("query", "")
    max_results = int(args.get("max_results", 5))
    type_filter = args.get("type_filter", "")  # 知识/经验/准知识/全部
    if type_filter == "全部":
        type_filter = ""

    if not query:
        return {"error": "Query is required."}

    engine = _get_cx_engine(vault_dir)
    if engine is None:
        return _simple_search(query, vault_dir, max_results, type_filter)

    try:
        notes = engine.search(query, max_results=max_results, type_filter=type_filter)
        return {
            "notes": [
                {
                    "title": n.get("title", ""),
                    "type": n.get("type", ""),
                    "confidence": n.get("confidence", 0),
                    "score": n.get("score", 0),
                    "position": n.get("position", ""),
                    "tags": n.get("tags", []),
                    "path": n.get("path", ""),
                }
                for n in notes
            ],
            "total_found": len(notes),
            "main_cloud": "",
        }
    except Exception as e:
        return {"error": f"Vault search failed: {e}", "notes": []}


def _simple_search(query: str, vault_dir: Path, max_results: int, type_filter: str) -> dict:
    """Fallback search when the note searcher is unavailable."""
    results = []
    query_lower = query.lower()

    search_dirs = []
    for name in ("知识", "准知识"):
        d = vault_dir / name
        if d.exists():
            search_dirs.append(d)

    for d in search_dirs:
        if not d.exists():
            continue
        for f in sorted(d.glob("**/*.md"))[:100]:
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
                if query_lower not in text.lower():
                    continue
                title = f.stem
                note_type = d.name
                fm_match = re.match(r'^---\s*\n(.*?)\n---', text, re.DOTALL)
                if fm_match:
                    for line in fm_match.group(1).split("\n"):
                        if line.startswith("title:"):
                            title = line.split(":", 1)[1].strip().strip('"')
                        elif line.startswith("type:"):
                            note_type = line.split(":", 1)[1].strip().strip('"')
                if type_filter and note_type != type_filter:
                    continue
                results.append({
                    "title": title,
                    "type": note_type,
                    "confidence": 0.5,
                    "score": 0.5,
                    "position": str(f.relative_to(vault_dir)),
                    "tags": [],
                })
                if len(results) >= max_results:
                    return {"notes": results, "total_found": len(results), "main_cloud": "(fallback)"}
            except Exception:
                continue

    return {"notes": results, "total_found": len(results), "main_cloud": "(fallback)"}


def tool_search_experience(args: dict, vault_dir: Path) -> dict:
    """Search experience notes for patterns matching a task."""
    task_desc = args.get("task_description", "")
    max_results = int(args.get("max_results", 5))

    if not task_desc:
        return {"error": "task_description is required."}

    engine = _get_cx_engine(vault_dir)
    if engine is None:
        return {"error": "Note searcher unavailable.", "notes": []}

    try:
        notes = engine.search(task_desc, max_results=max_results, type_filter="经验")
    except Exception as e:
        return {"error": f"Experience search failed: {e}", "notes": []}

    results = []
    for n in notes:
        path = n.get("path", "")
        fm = {}
        try:
            text = (vault_dir / path).read_text(encoding="utf-8", errors="replace")[:2000]
            m = re.match(r'^---\s*\n(.*?)\n---', text, re.DOTALL)
            if m:
                for line in m.group(1).split("\n"):
                    if ":" in line:
                        k, v = line.split(":", 1)
                        fm[k.strip()] = v.strip().strip('"')
        except Exception:
            pass
        results.append({
            "title": n.get("title", ""),
            "domain": fm.get("domain", ""),
            "confidence": n.get("confidence", 0.5),
            "activation_count": fm.get("activation_count", 0),
            "score": n.get("score", 0),
            "trigger": str(fm.get("trigger", ""))[:100],
            "position": path,
        })

    return {"notes": results, "total_found": len(results)}


def tool_read_cloud(args: dict, vault_dir: Path) -> dict:
    """List knowledge domains (replaces the old cloud cluster listing)."""
    domain = args.get("cloud_name", "") or ""

    try:
        from cortexia_note_search import SEARCH_ROOTS
    except Exception:
        SEARCH_ROOTS = ("知识", "准知识")

    domains = []
    for root in SEARCH_ROOTS:
        base = vault_dir / root
        if not base.exists():
            continue
        for sub in sorted(base.iterdir()):
            if not sub.is_dir():
                continue
            if domain and domain not in sub.name:
                continue
            count = sum(1 for _ in sub.glob("**/*.md"))
            domains.append({
                "name": sub.name,
                "root": root,
                "note_count": count,
                "path": str(sub.relative_to(vault_dir)),
            })

    domains.sort(key=lambda d: -d["note_count"])
    return {"clouds": domains[:50], "total": len(domains)}


# ---------------------------------------------------------------------------
# Web tools (web_search + web_fetch)
# ---------------------------------------------------------------------------

def _get_cx_web(vault_dir: Path):
    """Lazy-load cortexia-ai module for web_search access."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_tools_cx_web", str(vault_dir / "cortexia-ai.py")
        )
        cx = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cx)
        return cx
    except Exception:
        return None


def tool_web_search(args: dict, vault_dir: Path) -> dict:
    """Search the web using Cortexia's built-in search."""
    query = args.get("query", "")
    max_results = int(args.get("max_results", 5))

    if not query:
        return {"error": "Query is required."}

    cx_mod = _get_cx_web(vault_dir)
    if cx_mod is None:
        return {"error": "Web search unavailable (cortexia-ai.py not loaded)", "results": []}

    try:
        results = cx_mod.web_search(query, max_results)
        return {
            "results": [
                {
                    "title": r.get("title", ""),
                    "url": r.get("url", ""),
                    "snippet": r.get("snippet", ""),
                }
                for r in results[:max_results]
            ],
            "total": len(results),
        }
    except Exception as e:
        return {"error": f"Web search failed: {e}", "results": []}


def tool_web_fetch(args: dict, vault_dir: Path) -> dict:
    """Fetch a URL and return its content as text."""
    url = args.get("url", "")
    if not url:
        return {"error": "URL is required."}

    import requests
    try:
        resp = requests.get(
            url,
            timeout=15,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; Cortexia/0.1; +https://github.com/cortexia)",
            },
        )
        resp.raise_for_status()

        # Detect encoding
        content_type = resp.headers.get("content-type", "")
        if "charset=" in content_type:
            encoding = content_type.split("charset=")[-1].split(";")[0].strip()
        else:
            encoding = "utf-8"

        text = resp.content.decode(encoding, errors="replace")

        # Strip HTML if needed
        if resp.headers.get("content-type", "").startswith("text/html"):
            import re as _re
            text = _re.sub(r"<script[^>]*>.*?</script>", "", text, flags=_re.DOTALL)
            text = _re.sub(r"<style[^>]*>.*?</style>", "", text, flags=_re.DOTALL)
            text = _re.sub(r"<[^>]+>", " ", text)
            text = _re.sub(r"\s+", " ", text).strip()

        max_chars = 10000
        return {
            "content": text[:max_chars],
            "url": url,
            "truncated": len(text) > max_chars,
            "content_type": content_type.split(";")[0],
        }
    except requests.exceptions.Timeout:
        return {"error": f"Request to {url} timed out after 15 seconds."}
    except requests.exceptions.RequestException as e:
        return {"error": f"Failed to fetch {url}: {e}"}
    except Exception as e:
        return {"error": f"Web fetch error: {e}"}


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------

def _get_mcp_manager(vault_dir: Path):
    """Lazy-load MCP manager."""
    try:
        from cortexia_mcp import get_mcp_manager
        return get_mcp_manager(vault_dir)
    except Exception:
        return None


def tool_mcp_call(args: dict, vault_dir: Path) -> dict:
    """Call a tool on an MCP server."""
    server = args.get("server", "")
    tool_name = args.get("tool_name", "")
    arguments = args.get("arguments", {})

    if not server or not tool_name:
        return {"error": "Both 'server' and 'tool_name' are required."}

    manager = _get_mcp_manager(vault_dir)
    if manager is None:
        return {"error": "MCP client not available (cortexia_mcp module failed to load)"}

    import asyncio
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            # 已在事件循环中 → 创建新任务
            import asyncio.tasks
            fut = asyncio.run_coroutine_threadsafe(
                manager.call_tool(server, tool_name, arguments), loop
            )
            result = fut.result(timeout=30)
        else:
            result = loop.run_until_complete(
                manager.call_tool(server, tool_name, arguments)
            )
        return result
    except Exception as e:
        return {"error": f"MCP call failed: {e}", "is_error": True}


def tool_mcp_list(args: dict, vault_dir: Path) -> dict:
    """List all MCP servers and their tools."""
    manager = _get_mcp_manager(vault_dir)
    if manager is None:
        return {"error": "MCP client not available", "servers": []}

    import asyncio
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(
                manager.list_all_tools(), loop
            )
            all_tools = fut.result(timeout=15)
        else:
            all_tools = loop.run_until_complete(manager.list_all_tools())

        # 按服务器分组
        servers = {}
        for t in all_tools:
            srv = t.get("server", "?")
            if srv not in servers:
                servers[srv] = []
            servers[srv].append({
                "name": t.get("name", ""),
                "description": t.get("description", "")[:100],
            })

        return {
            "servers": [
                {
                    "name": name,
                    "tools": tools,
                    "tool_count": len(tools),
                }
                for name, tools in servers.items()
            ],
            "total_servers": len(servers),
            "total_tools": len(all_tools),
        }
    except Exception as e:
        return {"error": f"MCP list failed: {e}", "servers": []}


# ---------------------------------------------------------------------------
# Academic search tools (移植自 AutoSci: PKU DAIR Lab)
# ---------------------------------------------------------------------------

def _get_academic():
    """Lazy-load cortexia_academic module."""
    try:
        from cortexia_academic import search_papers, fetch_paper, daily_arxiv
        return {"search_papers": search_papers, "fetch_paper": fetch_paper, "daily_arxiv": daily_arxiv}
    except Exception:
        return None


def tool_search_academic(args: dict, vault_dir: Path) -> dict:
    """Search academic papers across arXiv and Semantic Scholar."""
    query = args.get("query", "")
    max_results = int(args.get("max_results", 10))
    source = args.get("source", "all")

    if not query:
        return {"error": "Query is required."}

    acad = _get_academic()
    if acad is None:
        return {"error": "Academic search unavailable (cortexia_academic module failed to load)", "papers": []}

    sources_map = {"all": ["arxiv", "s2"], "arxiv": ["arxiv"], "s2": ["s2"]}
    sources = sources_map.get(source, ["arxiv", "s2"])

    try:
        result = acad["search_papers"](query, sources=sources, limit=max_results)
        papers = result.get("papers", [])

        # Format for display
        formatted = []
        for p in papers:
            entry = {
                "title": p.get("title", "?"),
                "authors": p.get("authors", []),
                "source": p.get("_source", "unknown"),
                "year": p.get("year", "?"),
            }

            # arXiv paper
            if p.get("arxiv_id"):
                entry["arxiv_id"] = p["arxiv_id"]
                entry["url"] = f"https://arxiv.org/abs/{p['arxiv_id']}"

            # S2 paper
            if p.get("paperId"):
                entry["s2_id"] = p["paperId"]
                entry["url"] = entry.get("url") or f"https://www.semanticscholar.org/paper/{p['paperId']}"

            # Citation count
            if p.get("citationCount") is not None:
                entry["citations"] = p["citationCount"]
            if p.get("citation_count") is not None:
                entry["citations"] = p["citation_count"]

            # Abstract (truncated)
            abstract = p.get("abstract", "")
            if abstract:
                entry["abstract"] = abstract[:200] + ("..." if len(abstract) > 200 else "")

            formatted.append(entry)

        return {
            "papers": formatted,
            "total": result.get("total", len(formatted)),
            "source_counts": result.get("source_counts", {}),
        }
    except Exception as e:
        return {"error": f"Academic search failed: {e}", "papers": []}


def tool_fetch_paper(args: dict, vault_dir: Path) -> dict:
    """Get detailed paper information including citations and references."""
    arxiv_id = args.get("arxiv_id", "")

    if not arxiv_id:
        return {"error": "arxiv_id is required."}

    acad = _get_academic()
    if acad is None:
        return {"error": "Academic module unavailable"}

    try:
        result = acad["fetch_paper"](arxiv_id)
        return result
    except Exception as e:
        return {"error": f"Paper fetch failed: {e}"}


# ---------------------------------------------------------------------------
# Knowledge graph tools (基于 cortexia_knowledge_graph.py)
# ---------------------------------------------------------------------------

def _get_graph(vault_dir: Path):
    """Lazy-load KnowledgeGraph."""
    try:
        from cortexia_knowledge_graph import KnowledgeGraph
        return KnowledgeGraph(vault_dir)
    except Exception:
        return None


def tool_graph_add_edge(args: dict, vault_dir: Path) -> dict:
    """Add a typed edge to the knowledge graph."""
    from_id = args.get("from_id", "")
    to_id = args.get("to_id", "")
    edge_type = args.get("edge_type", "")
    confidence = args.get("confidence", "medium")

    if not from_id or not to_id or not edge_type:
        return {"error": "from_id, to_id, and edge_type are required."}

    kg = _get_graph(vault_dir)
    if kg is None:
        return {"error": "Knowledge graph unavailable."}

    attrs = {"confidence": confidence}
    result = kg.add_edge(from_id, to_id, edge_type, attrs)
    return result


def tool_graph_query(args: dict, vault_dir: Path) -> dict:
    """Query the knowledge graph: neighbors, path, or stats."""
    mode = args.get("mode", "stats")

    kg = _get_graph(vault_dir)
    if kg is None:
        return {"error": "Knowledge graph unavailable."}

    if mode == "neighbors":
        node_id = args.get("node_id", "")
        if not node_id:
            return {"error": "node_id is required for neighbors mode."}
        depth = int(args.get("depth", 1))
        direction = args.get("direction", "both")
        result = kg.neighbors(node_id, depth=depth, direction=direction)
        # Format for LLM consumption
        return {
            "mode": "neighbors",
            "node": result["node"],
            "total_neighbors": result["total_neighbors"],
            "neighbors": [
                {"id": n.get("id", "?"), "title": n.get("title", "?"), "type": n.get("type", "?")}
                for n in result["neighbors"]
            ],
            "relationships": [
                {
                    "from": kg._title(e["from"]),
                    "to": kg._title(e["to"]),
                    "type": e["type"],
                    "description": __import__("cortexia_knowledge_graph", fromlist=["EDGE_TYPES"]).EDGE_TYPES.get(e["type"], {}).get("description", e["type"]),
                }
                for e in result["edges"]
            ],
        }

    elif mode == "path":
        from_id = args.get("node_id", "")
        to_id = args.get("target_id", "")
        if not from_id or not to_id:
            return {"error": "node_id (from) and target_id (to) are required for path mode."}
        paths = kg.find_path(from_id, to_id)
        return {
            "mode": "path",
            "from": from_id,
            "to": to_id,
            "total_paths": len(paths),
            "paths": [
                [
                    {
                        "from": kg._title(e["from"]),
                        "to": kg._title(e["to"]),
                        "type": e["type"],
                    }
                    for e in path
                ]
                for path in paths[:5]
            ],
        }

    elif mode == "stats":
        return kg.stats()

    return {"error": f"Unknown mode: {mode}"}


def tool_graph_context(args: dict, vault_dir: Path) -> dict:
    """Compile knowledge graph context for an entity."""
    entity_id = args.get("entity_id", "")
    max_chars = int(args.get("max_chars", 4000))

    if not entity_id:
        return {"error": "entity_id is required."}

    kg = _get_graph(vault_dir)
    if kg is None:
        return {"error": "Knowledge graph unavailable."}

    context = kg.compile_context(entity_id, max_chars=max_chars)
    entity = kg.get_entity(entity_id)

    return {
        "entity_id": entity_id,
        "entity_title": entity.get("title", entity_id) if entity else entity_id,
        "context": context,
        "chars": len(context),
    }


# ---------------------------------------------------------------------------
# Cross-model review tools (基于 cortexia_review.py，移植自 AutoSci)
# ---------------------------------------------------------------------------

def _get_review():
    """Lazy-load cortexia_review module."""
    try:
        import cortexia_review as rev
        return rev
    except Exception:
        return None


def tool_review(args: dict, vault_dir: Path) -> dict:
    """Cross-model review using a second LLM."""
    prompt = args.get("prompt", "")
    mode = args.get("mode", "general")
    context = args.get("context", "")

    if not prompt:
        return {"error": "Prompt is required."}

    rev = _get_review()
    if rev is None:
        return {"error": "Review module unavailable."}

    if not rev.REVIEW_AVAILABLE:
        return {
            "error": "跨模型审稿未配置。需要在 .env 中设置:\n"
                     "  LLM_API_KEY=<your-api-key>\n"
                     "  LLM_BASE_URL=<api-base-url> (如 https://api.deepseek.com/v1)\n"
                     "  LLM_MODEL=<model-name> (如 deepseek-chat)\n"
                     "或者用 mcp_call 调用 llm-review MCP 服务器。"
        }

    try:
        if mode == "code":
            result = rev.review_code(prompt, context)
        elif mode == "idea":
            result = rev.review_idea(prompt)
        elif mode == "adversarial":
            result = rev.adversarial_question(prompt, context)
        elif mode == "self_check":
            result = rev.self_check(prompt)
        else:
            system = context or None
            result = rev.review(prompt, system_prompt=system)

        if result.get("success"):
            return {
                "mode": mode,
                "content": result["content"],
                "chars": len(result["content"]),
            }
        return {"error": result.get("error", "Review failed")}
    except Exception as e:
        return {"error": f"Review failed: {e}"}


def tool_review_config(args: dict, vault_dir: Path) -> dict:
    """Check review system configuration."""
    rev = _get_review()
    if rev is None:
        return {"available": False, "error": "Review module not loaded"}
    return rev.check_config()


# ---------------------------------------------------------------------------
# Paper ingest tools (移植自 AutoSci: PKU DAIR Lab)
# ---------------------------------------------------------------------------

def _get_ingest():
    """Lazy-load cortexia_ingest module."""
    try:
        from cortexia_ingest import ingest_paper
        return ingest_paper
    except Exception:
        return None


def tool_ingest_paper(args: dict, vault_dir: Path) -> dict:
    """Ingest a research paper into the knowledge base."""
    source = args.get("source", "")
    download_pdf = args.get("download_pdf", True)
    extract_text = args.get("extract_text", True)

    if not source:
        return {"error": "Source is required (arXiv URL, arXiv ID, or PDF path)."}

    ingest = _get_ingest()
    if ingest is None:
        return {"error": "Paper ingest unavailable (cortexia_ingest module failed to load)"}

    try:
        result = ingest(
            source,
            vault_dir=vault_dir,
            download_pdf=download_pdf,
            extract_text=extract_text,
        )
        if result.get("success"):
            return {
                "success": True,
                "path": result["path"],
                "title": result.get("title", ""),
                "arxiv_id": result.get("arxiv_id", ""),
                "citation_count": result.get("citation_count", 0),
                "message": f"论文已摄入: {result.get('title', '')} → {result['path']}",
            }
        return {"error": result.get("error", "Ingest failed")}
    except Exception as e:
        return {"error": f"Ingest failed: {e}"}


# ---------------------------------------------------------------------------
# Novelty check tools (移植自 AutoSci: PKU DAIR Lab)
# ---------------------------------------------------------------------------

def _get_novelty():
    """Lazy-load cortexia_novelty module."""
    try:
        from cortexia_novelty import check_novelty
        return check_novelty
    except Exception:
        return None


def tool_check_novelty(args: dict, vault_dir: Path) -> dict:
    """Check novelty of a research idea."""
    idea = args.get("idea", "")
    domain = args.get("domain", "")

    if not idea:
        return {"error": "Idea description is required."}

    nv = _get_novelty()
    if nv is None:
        return {"error": "Novelty check unavailable (cortexia_novelty module failed to load)"}

    try:
        report = nv(idea, domain=domain, vault_dir=vault_dir)
        return {
            "success": True,
            "novelty_score": report.get("novelty_score", 0),
            "verdict": report.get("verdict", ""),
            "existing_work_count": len(report.get("existing_work", [])),
            "existing_work": report.get("existing_work", [])[:5],
            "overlaps": report.get("overlaps", []),
            "suggestions": report.get("suggestions", []),
            "llm_assessment": report.get("llm_assessment", "")[:1500],
            "details": report.get("details", {}),
        }
    except Exception as e:
        return {"error": f"Novelty check failed: {e}"}


# ---------------------------------------------------------------------------
# Dispatch table
# ---------------------------------------------------------------------------

def tool_skill(args: dict, vault_dir: Path) -> dict:
    """读取技能正文。技能目录在 vault 根下，与 cortexia_skills 的扫描规则一致。"""
    from cortexia_skills import discover_skills, load_skill_body

    name = str(args.get("name") or "").strip()
    if not name:
        return {"error": "name is required"}
    body = load_skill_body(name, discover_skills())
    if body is None:
        available = ", ".join(sorted(discover_skills()))
        return {"error": f"未知技能: {name}. 可用: {available}"}
    return {"name": name, "content": body, "ok": True}


TOOL_FUNCTIONS = {
    "skill": tool_skill,
    "read": tool_read,
    "write": tool_write,
    "edit": tool_edit,
    "glob": tool_glob,
    "grep": tool_grep,
    "bash": tool_bash,
    "search_vault": tool_search_vault,
    "search_experience": tool_search_experience,
    "read_cloud": tool_read_cloud,
    "web_search": tool_web_search,
    "web_fetch": tool_web_fetch,
    "mcp_call": tool_mcp_call,
    "mcp_list": tool_mcp_list,
    "search_academic": tool_search_academic,
    "fetch_paper": tool_fetch_paper,
    "graph_add_edge": tool_graph_add_edge,
    "graph_query": tool_graph_query,
    "graph_context": tool_graph_context,
    "review": tool_review,
    "review_config": tool_review_config,
    "ingest_paper": tool_ingest_paper,
    "check_novelty": tool_check_novelty,
}


def execute_tool(tool_name: str, args: dict, vault_dir: Path) -> dict:
    """Dispatch to the correct tool function and return its result."""
    if not isinstance(args, dict):
        return {"error": f"Invalid arguments type: expected dict, got {type(args).__name__}"}
    func = TOOL_FUNCTIONS.get(tool_name)
    if not func:
        return {"error": f"Unknown tool: {tool_name}. Available: {', '.join(TOOL_FUNCTIONS)}"}
    return func(args, vault_dir)


def summarize_args(tool_name: str, args: dict) -> str:
    """Short human-readable summary of tool arguments for logging."""
    if not isinstance(args, dict):
        return str(args)
    if tool_name in ("read",):
        return args.get("file_path", "?")
    if tool_name == "write":
        fp = args.get("file_path", "?")
        content = args.get("content", "")
        return f"{fp} ({len(content)} chars)"
    if tool_name == "edit":
        return f"{args.get('file_path', '?')} (SEARCH/REPLACE)"
    if tool_name == "glob":
        return args.get("pattern", "?")
    if tool_name == "grep":
        return f"/{args.get('pattern', '?')}/ in {args.get('glob', '*')}"
    if tool_name == "bash":
        return (args.get("command", "?")[:80])
    if tool_name == "search_vault":
        return f"'{args.get('query', '?')}' ({args.get('max_results', 5)}条)"
    if tool_name == "search_experience":
        return f"'{args.get('task_description', '?')}'"
    if tool_name == "read_cloud":
        return args.get("cloud_name", "全部")
    if tool_name == "web_search":
        return f"'{args.get('query', '?')}' ({args.get('max_results', 5)}条)"
    if tool_name == "web_fetch":
        return args.get("url", "?")
    if tool_name == "mcp_call":
        return f"{args.get('server', '?')}:{args.get('tool_name', '?')}"
    if tool_name == "mcp_list":
        return "列出所有 MCP 工具"
    if tool_name == "search_academic":
        return f"'{args.get('query', '?')}' ({args.get('max_results', 10)}条)"
    if tool_name == "fetch_paper":
        return args.get("arxiv_id", "?")
    if tool_name == "graph_add_edge":
        return f"{args.get('from_id','?')} --[{args.get('edge_type','?')}]--> {args.get('to_id','?')}"
    if tool_name == "graph_query":
        return f"{args.get('mode','?')}({args.get('node_id','')})"
    if tool_name == "graph_context":
        return args.get("entity_id", "?")
    if tool_name == "review":
        return f"mode={args.get('mode','general')}, prompt={args.get('prompt','?')[:60]}"
    if tool_name == "review_config":
        return "检查审稿配置"
    if tool_name == "ingest_paper":
        return args.get("source", "?")[:80]
    if tool_name == "check_novelty":
        return f"'{args.get('idea', '?')[:60]}' (domain: {args.get('domain', '无')})"
    return str(args)
