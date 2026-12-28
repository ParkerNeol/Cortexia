#!/usr/bin/env python3
"""cortexia_workspace_tools — 受限的七个工作区工具

- read_file / list_dir / glob_files / grep_search   （读取组）
- write_file / apply_patch                          （修改组）
- execute_command                                   （执行组）

设计移植自 OpenCode（packages/core/src/tool 与 packages/util/src/patch.ts）：

- 工具描述与参数说明直接对应 OpenCode 的模型提示词，参数名按 Cortexia 现有契约保留。
- apply_patch 采用 OpenCode 的补丁语言：*** Begin Patch / Add File / Update File /
  Delete File / Move to / @@ 上下文 / *** End of File，解析与匹配规则逐条对齐。
- 命令安全：在原有危险命令正则之上，增加 OpenCode 风格的 shell 扫描
  （引号/转义/命令替换/heredoc/复合命令），无法静态分析的命令一律拒绝。

所有路径都经过 cortexia_workspace.Workspace 校验，只能在
D:\\Desktop\\Cortexia\\workspace 下操作。写入和命令还要经过
cortexia_permissions.ToolPermission 审批。
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from cortexia_permissions import PermissionDenied, ToolPermission
from cortexia_workspace import MAX_READ_BYTES, Workspace, WorkspaceViolation
import cortexia_tool_runtime as tool_runtime

MAX_OUTPUT_CHARS = 8_000
MAX_ERROR_CHARS = 4_000
MAX_TIMEOUT_SECONDS = 300
DEFAULT_TIMEOUT_SECONDS = 60
MAX_WRITE_BYTES = 2 * 1024 * 1024
BINARY_PROBE_BYTES = 8 * 1024
GB18030_CONTROL_RATIO = 0.02
GREP_MAX_FILES = 20_000
GREP_MAX_LINE_CHARS = 2_000
GREP_SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".next",
}
LINE_CHAR_LIMIT = 2_000
OUTPUT_LINE_LIMIT = 200
OUTPUT_TOKEN_LIMIT = 4_000
LIST_MAX_DEPTH = 10
PATCH_MAX_BYTES = 1024 * 1024
PATCH_MAX_HUNKS = 200
BASH_CANDIDATES = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
)
TASKKILL_EXE = r"C:\Windows\System32\taskkill.exe"
PWD_MARKER = "__CORTEXIA_PWD__"


# ---------------------------------------------------------------------------
# 工具定义（JSON Schema + 模型提示词）
# ---------------------------------------------------------------------------

READ_TOOLKIT = ("list_dir", "read_file", "grep_search", "glob_files")
MODIFY_TOOLKIT = ("write_file", "apply_patch")
EXEC_TOOLKIT = ("execute_command",)
TOOLKITS: dict[str, tuple[str, ...]] = {
    "read": READ_TOOLKIT,
    "modify": MODIFY_TOOLKIT,
    "exec": EXEC_TOOLKIT,
}
ALL_WORKSPACE_TOOLS = READ_TOOLKIT + MODIFY_TOOLKIT + EXEC_TOOLKIT


def toolkit_for(intent_action: str) -> tuple[str, ...]:
    """按意图动作挑选工具组。读取类只给读取组，修改类给读取+修改，执行类给读取+执行。"""
    action = (intent_action or "").strip().lower()
    if action in ("write", "edit", "create", "modify", "patch", "delete"):
        return READ_TOOLKIT + MODIFY_TOOLKIT
    if action in ("execute", "shell", "run"):
        return READ_TOOLKIT + EXEC_TOOLKIT
    return READ_TOOLKIT


PATCH_TOOL_DESCRIPTION = """Use the apply_patch tool to edit files. Your patch language is a stripped-down, file-oriented diff format designed to be easy to parse and safe to apply. You can think of it as a high-level envelope:

*** Begin Patch
[ one or more file sections ]
*** End Patch

Within that envelope, you get a sequence of file operations.
You MUST include a header to specify the action you are taking.
Each operation starts with one of three headers:

*** Add File: <path> - create a new file. Every following line is a + line (the initial contents).
*** Delete File: <path> - remove an existing file. Nothing follows.
*** Update File: <path> - patch an existing file in place (optionally with a rename).

Example patch:

*** Begin Patch
*** Add File: hello.txt
+Hello world
*** Update File: src/app.py
*** Move to: src/main.py
@@ def greet():
-print("Hi")
+print("Hello, world!")
*** Delete File: obsolete.txt
*** End Patch

It is important to remember:

- You must include a header with your intended action (Add/Delete/Update)
- You must prefix new lines with `+` even when creating a new file
- Every line of an update hunk must start with ' ' (context), '+' (added) or '-' (removed); use @@ to anchor a hunk to a nearby line
- An empty update hunk or a line that does not start with one of those prefixes is rejected
- Paths are workspace-relative; absolute paths and '..' escapes are rejected"""


WORKSPACE_TOOLS = [
    {
        "name": "list_dir",
        "description": (
            "List files and directories inside the Cortexia workspace. "
            "Non-recursive by default; set recursive=true with max_depth to walk down. "
            "Each entry carries its workspace-relative path, type, size and mtime."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Workspace-relative directory (default: workspace root)",
                },
                "include_hidden": {
                    "type": "boolean",
                    "description": "Include dot files (default false)",
                },
                "recursive": {
                    "type": "boolean",
                    "description": "Walk subdirectories (default false)",
                },
                "max_depth": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                    "description": "Recursion depth when recursive=true (default 3)",
                },
                "max_entries": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5000,
                    "description": "Maximum entries to return (default 500)",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_file",
        "description": (
            "Read the contents of a UTF-8 text file inside the Cortexia workspace. "
            "Paths are relative to the workspace root; absolute paths and '..' escapes are rejected. "
            "The response reports the 1-based line range it returned and how many lines the file has. "
            "Use offset and limit to read large files in sections. "
            "Prefer one larger read over many small slices, and use grep_search to find specific content in large files."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Workspace-relative file path, e.g. notes/plan.md",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "1-based line to start reading from",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 2000,
                    "description": "Maximum number of lines to read (defaults to and capped at 2000)",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grep_search",
        "description": (
            "Search file contents using ripgrep's regular expression syntax or literal text matching. "
            "Use it to locate specific code, symbols, or text patterns, and narrow searches with path or glob. "
            "Returns matching file paths, line numbers, and line previews. "
            "Falls back to a slower Python scan when ripgrep is unavailable; the response says which backend ran."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Regular expression or literal text to match in file contents.",
                },
                "path": {
                    "type": "string",
                    "description": "Workspace-relative directory to search (default: workspace root)",
                },
                "glob": {
                    "type": "string",
                    "description": 'Glob pattern to filter files (for example, "*.js" or "*.{ts,tsx}")',
                },
                "literal": {
                    "type": "boolean",
                    "description": "Treat pattern as exact text instead of a regular expression (default: false).",
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "Use case-sensitive matching (default: false).",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "description": "Maximum number of matching lines to return (default 100)",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 120,
                    "description": "Search timeout in seconds (default 30)",
                },
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "glob_files",
        "description": (
            'Search file paths using a glob pattern (examples: "**/*.ts", "src/**/*.tsx"). '
            "Returns workspace-relative POSIX paths, one per line."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Glob pattern relative to the search root, e.g. **/*.py",
                },
                "path": {
                    "type": "string",
                    "description": "Workspace-relative directory to start from (default: workspace root)",
                },
                "max_results": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5000,
                    "description": "Maximum number of paths to return (default 500)",
                },
                "include_dirs": {
                    "type": "boolean",
                    "description": "Also return matching directories (default false)",
                },
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "write_file",
        "description": (
            "Writes a file to the workspace, overwriting if one exists. "
            "Missing parent directories are created automatically. "
            "Set overwrite=true to replace an existing file. "
            "Use this tool to create new files or overwrite existing files. For partial changes, use apply_patch instead."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Workspace-relative file path",
                },
                "content": {
                    "type": "string",
                    "description": "Full file content",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Replace an existing file (default false)",
                },
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "apply_patch",
        "description": (
            PATCH_TOOL_DESCRIPTION
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "patchText": {
                    "type": "string",
                    "description": "The full patch text describing add, update, and delete operations",
                },
                "path": {
                    "type": "string",
                    "description": "Legacy single-file mode: workspace-relative file path (used only with old_text/new_text)",
                },
                "old_text": {
                    "type": "string",
                    "description": "Legacy single-file mode: exact text to replace; must match uniquely unless replace_all=true",
                },
                "new_text": {
                    "type": "string",
                    "description": "Legacy single-file mode: replacement text (empty string deletes old_text)",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "Legacy single-file mode: replace every match (default false)",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "execute_command",
        "description": (
            "Execute a shell command and return its output. Commands run in Git Bash on Windows. "
            "The working directory must stay inside the workspace. "
            "Quote file paths containing spaces or special characters. "
            "Prefer dedicated tools over shell commands when possible. "
            "When output is large, a truncated preview is returned. "
            "Commands that cannot be statically analyzed (command substitution, heredocs, compound "
            "statements, dynamic command names) are rejected; destructive commands and paths outside "
            "the workspace are blocked or require approval."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command string to execute",
                },
                "description": {
                    "type": "string",
                    "description": "Short explanation of why this command is needed",
                },
                "cwd": {
                    "type": "string",
                    "description": (
                        "Workspace-relative working directory. When omitted, the directory "
                        "left by the previous command in this session is reused."
                    ),
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TIMEOUT_SECONDS,
                    "description": "Command timeout in seconds (default 60)",
                },
            },
            "required": ["command", "description"],
            "additionalProperties": False,
        },
    },
]

WORKSPACE_TOOL_FUNCTIONS: dict[str, Callable[[dict, "WorkspaceToolContext"], dict]] = {}


# ---------------------------------------------------------------------------
# 补丁语言（移植自 OpenCode util/patch.ts）
# ---------------------------------------------------------------------------



class PatchError(ValueError):
    """补丁格式或应用失败。"""


@dataclass
class PatchChunk:
    old_lines: list[str]
    new_lines: list[str]
    change_context: str | None = None
    end_of_file: bool = False


@dataclass
class PatchHunk:
    type: str  # add | delete | update
    path: str
    contents: str = ""
    move_path: str | None = None
    chunks: list[PatchChunk] | None = None


def _strip_heredoc(text: str) -> str:
    match = re.match(r"^(?:cat\s+)?<<(['\"]?)(\w+)\1\s*\n([\s\S]*?)\n\2\s*$", text)
    return match.group(3) if match else text


def _is_patch_boundary(line: str) -> bool:
    return (
        line == "*** End Patch"
        or line.startswith("*** Add File: ")
        or line.startswith("*** Delete File: ")
        or line.startswith("*** Update File: ")
    )


def parse_patch(patch_text: str) -> list[PatchHunk]:
    """严格解析补丁。任何格式问题都抛 PatchError，不做猜测。"""
    if not isinstance(patch_text, str):
        raise PatchError("patchText must be a string")
    lines = [
        line[:-1] if line.endswith("\r") else line
        for line in _strip_heredoc(patch_text.strip()).split("\n")
    ]
    begin = 0 if lines and lines[0].strip() == "*** Begin Patch" else -1
    end = len(lines) - 1 if lines and lines[-1].strip() == "*** End Patch" else -1
    if begin == -1:
        raise PatchError("The first line of the patch must be '*** Begin Patch'")
    if end == -1 or begin >= end:
        raise PatchError("The last line of the patch must be '*** End Patch'")

    hunks: list[PatchHunk] = []
    index = begin + 1
    while index < end:
        line = lines[index]
        header = line.strip()
        if (
            index == begin + 1
            and header.startswith("*** Environment ID:")
            and header[len("*** Environment ID:"):].strip()
        ):
            index += 1
            continue
        if header.startswith("*** Add File: "):
            path = header[len("*** Add File: "):].strip()
            content, index = _parse_add(lines, index + 1, end, path)
            hunks.append(PatchHunk(type="add", path=path, contents=content))
            continue
        if header.startswith("*** Delete File: "):
            path = header[len("*** Delete File: "):].strip()
            nxt = lines[index + 1].strip() if index + 1 < end else None
            if nxt is not None and not _is_patch_boundary(nxt):
                if nxt.startswith("*** "):
                    raise PatchError(
                        f"Invalid hunk at line {index + 2}: '{nxt}' is not a valid hunk header"
                    )
                raise PatchError(
                    f"Invalid hunk at line {index + 2}: Unexpected line after Delete File "
                    f"'{path}': '{nxt}'. Delete hunks do not contain body lines"
                )
            hunks.append(PatchHunk(type="delete", path=path))
            index += 1
            continue
        if header.startswith("*** Update File: "):
            path = header[len("*** Update File: "):].strip()
            nxt = index + 1
            while nxt < end and lines[nxt].rstrip() == "*** End of File":
                nxt += 1
            move_path = None
            move = lines[nxt].rstrip() if nxt < end else None
            if move is not None and (move == "*** Move to:" or move.startswith("*** Move to: ")):
                move_path = move[len("*** Move to: "):].strip()
                if not move_path:
                    raise PatchError(
                        f"Invalid hunk at line {nxt + 1}: Move destination for '{path}' must not be empty"
                    )
                nxt += 1
            chunks, index = _parse_update(lines, nxt, end, path, index)
            hunks.append(PatchHunk(type="update", path=path, move_path=move_path, chunks=chunks))
            continue
        raise PatchError(
            f"Invalid hunk at line {index + 1}: '{header}' is not a valid hunk header. "
            "Valid hunk headers: '*** Add File: {path}', '*** Delete File: {path}', "
            "'*** Update File: {path}'"
        )
    return hunks


def _parse_add(lines: list[str], start: int, end: int, path: str) -> tuple[str, int]:
    content: list[str] = []
    index = start
    while index < end and not _is_patch_boundary(lines[index].strip()):
        if not lines[index].startswith("+"):
            line = lines[index].strip()
            raise PatchError(
                f"Invalid hunk at line {index + 1}: Invalid Add File line for '{path}': "
                f"expected a line starting with '+', got '{line}'"
            )
        content.append(lines[index][1:])
        index += 1
    return "\n".join(content), index


def _parse_update(
    lines: list[str], start: int, end: int, path: str, hunk: int
) -> tuple[list[PatchChunk], int]:
    chunks: list[PatchChunk] = []
    index = start
    after_end_of_file = False
    while index < end:
        line = lines[index]
        update_line = line.rstrip()
        if after_end_of_file:
            if update_line == "":
                index += 1
                continue
            if update_line == "@@" or update_line.startswith("@@ "):
                after_end_of_file = False
            elif _is_patch_boundary(update_line):
                break
            else:
                raise PatchError(
                    f"Invalid hunk at line {index + 1}: Expected update hunk to start with a "
                    f"@@ context marker, got: '{line}'"
                )
        if update_line == "*** End of File":
            chunk = chunks[-1] if chunks else None
            if chunk is not None and not chunk.old_lines and not chunk.new_lines:
                raise PatchError(
                    f"Invalid hunk at line {index + 1}: Update hunk does not contain any lines"
                )
            if chunk is not None:
                chunk.end_of_file = True
                after_end_of_file = True
            index += 1
            continue
        if _is_patch_boundary(update_line):
            break
        if update_line == "@@" or update_line.startswith("@@ "):
            previous = chunks[-1] if chunks else None
            if previous is not None and not previous.old_lines and not previous.new_lines:
                raise PatchError(
                    f"Invalid hunk at line {index + 1}: Unexpected line found in update hunk: "
                    f"'{line}'. Every line should start with ' ' (context line), '+' (added line), "
                    "or '-' (removed line)"
                )
            chunks.append(
                PatchChunk(
                    old_lines=[],
                    new_lines=[],
                    change_context=None if update_line == "@@" else update_line[len("@@ "):],
                )
            )
            index += 1
            continue
        if not chunks:
            chunks.append(PatchChunk(old_lines=[], new_lines=[]))
        chunk = chunks[-1]
        if line == "":
            chunk.old_lines.append("")
            chunk.new_lines.append("")
            index += 1
            continue
        if line.startswith(" "):
            chunk.old_lines.append(line[1:])
            chunk.new_lines.append(line[1:])
            index += 1
            continue
        if line.startswith("-"):
            chunk.old_lines.append(line[1:])
            index += 1
            continue
        if line.startswith("+"):
            chunk.new_lines.append(line[1:])
            index += 1
            continue
        populated = bool(chunk.old_lines or chunk.new_lines)
        raise PatchError(
            f"Invalid hunk at line {index + 1}: "
            + (
                f"Expected update hunk to start with a @@ context marker, got: '{line}'"
                if populated
                else f"Unexpected line found in update hunk: '{line}'. Every line should start "
                "with ' ' (context line), '+' (added line), or '-' (removed line)"
            )
        )
    if not chunks:
        raise PatchError(
            f"Invalid hunk at line {hunk + 1}: Update file hunk for path '{path}' is empty"
        )
    last = chunks[-1]
    if not last.old_lines and not last.new_lines:
        line = lines[index].strip() if index < len(lines) else ""
        if line == "*** End Patch":
            raise PatchError(f"Invalid hunk at line {index + 1}: Update hunk does not contain any lines")
        raise PatchError(
            f"Invalid hunk at line {index + 1}: Unexpected line found in update hunk: '{line}'. "
            "Every line should start with ' ' (context line), '+' (added line), or '-' (removed line)"
        )
    return chunks, index


def _patch_normalize(value: str) -> str:
    return (
        value.replace("\u2018", "'").replace("\u2019", "'")
        .replace("\u201a", "'").replace("\u201b", "'")
        .replace("\u201c", '"').replace("\u201d", '"')
        .replace("\u201e", '"').replace("\u201f", '"')
        .replace("\u2010", "-").replace("\u2011", "-")
        .replace("\u2012", "-").replace("\u2013", "-")
        .replace("\u2014", "-").replace("\u2015", "-")
        .replace("\u2212", "-")
        .replace("\u00a0", " ")
        .replace("\u2002", " ").replace("\u2003", " ").replace("\u2004", " ")
        .replace("\u2005", " ").replace("\u2006", " ").replace("\u2007", " ")
        .replace("\u2008", " ").replace("\u2009", " ").replace("\u200a", " ")
        .replace("\u202f", " ").replace("\u205f", " ").replace("\u3000", " ")
    )


_PATCH_COMPARE_TIERS = (
    lambda left, right: left == right,
    lambda left, right: left.rstrip() == right.rstrip(),
    lambda left, right: left.strip() == right.strip(),
    lambda left, right: _patch_normalize(left.strip()) == _patch_normalize(right.strip()),
)


def _patch_seek(lines: list[str], pattern: list[str], start: int, eof: bool = False) -> int:
    if not pattern:
        return -1

    def matches(offset: int, compare) -> bool:
        return all(compare(lines[offset + i], pattern[i]) for i in range(len(pattern)))

    if eof:
        offset = len(lines) - len(pattern)
        if offset < start:
            return -1
        for compare in _PATCH_COMPARE_TIERS:
            if matches(offset, compare):
                return offset
        return -1
    for compare in _PATCH_COMPARE_TIERS:
        for offset in range(start, len(lines) - len(pattern) + 1):
            if matches(offset, compare):
                return offset
    return -1


def _patch_replacements(lines: list[str], path: str, chunks: list[PatchChunk]):
    replacements: list[tuple[int, int, list[str]]] = []
    line_index = 0
    for chunk in chunks:
        if chunk.change_context:
            context = _patch_seek(lines, [chunk.change_context], line_index)
            if context == -1:
                raise PatchError(f"Failed to find context '{chunk.change_context}' in {path}")
            line_index = context + 1
        if not chunk.old_lines:
            replacements.append((len(lines), 0, chunk.new_lines))
            continue
        old_lines = list(chunk.old_lines)
        new_lines = list(chunk.new_lines)
        found = _patch_seek(lines, old_lines, line_index, chunk.end_of_file)
        if found == -1 and old_lines and old_lines[-1] == "":
            old_lines = old_lines[:-1]
            if new_lines and new_lines[-1] == "":
                new_lines = new_lines[:-1]
            found = _patch_seek(lines, old_lines, line_index, chunk.end_of_file)
        if found == -1 and all(line == "" for line in chunk.old_lines):
            expected = (
                "an expected blank line"
                if len(chunk.old_lines) == 1
                else f"{len(chunk.old_lines)} consecutive blank lines"
            )
            raise PatchError(f"Failed to find {expected} in {path}")
        if found == -1:
            raise PatchError(
                f"Failed to find expected lines in {path}:\n" + "\n".join(chunk.old_lines)
            )
        replacements.append((found, len(old_lines), new_lines))
        line_index = found + len(old_lines)
    return sorted(replacements, key=lambda item: item[0])


def derive_patch(path: str, chunks: list[PatchChunk], original: str) -> tuple[str, bool]:
    """把 update 块应用到原文，返回 (新内容, 是否带 BOM)。

    补丁里的行永远用 LF 书写。文件本身是 CRLF 时，先统一成 LF 匹配，
    写回时再还原 CRLF，避免 CRLF 文件匹配失败或被改写成 LF。
    """
    bom = original.startswith("﻿")
    text = original.lstrip("﻿")
    crlf = "\r\n" in text
    if crlf:
        text = text.replace("\r\n", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for start, remove, insert in reversed(_patch_replacements(lines, path, chunks)):
        lines[start:start + remove] = insert
    if not lines or lines[-1] != "":
        lines.append("")
    content = "\n".join(lines)
    if crlf:
        content = content.replace("\n", "\r\n")
    return content, bom or content.startswith("﻿")

# ---------------------------------------------------------------------------
# 命令静态分析（移植自 OpenCode shell/scan.ts 的保守子集）
# ---------------------------------------------------------------------------

_SHELL_MAX_INPUT = 64 * 1024
_SHELL_PRECOMMANDS = {"builtin", "command", "time", "coproc", "!"}
_SHELL_DECLARATIONS = {"declare", "typeset", "export", "readonly", "local", "unset", "unsetenv"}
_SHELL_KEYWORDS = {
    "if", "then", "elif", "else", "fi", "for", "while", "until", "do", "done",
    "case", "esac", "select", "in", "function", "repeat",
}
_SHELL_DYNAMIC_BUILTINS = {"eval", "source", ".", "exec", "xargs", "alias", "set", "shopt"}
_SHELL_CWD_COMMANDS = {"cd", "chdir", "pushd", "popd", "set-location", "push-location"}
_SHELL_OPERATORS = ("&&", "||", "|&", ";;", ";&", "|", ";", "&", "(", ")")
_SHELL_REDIRECTS = ("&>>", "&>", "<<<", "<<-", "<<", "<>", "<&", ">&", ">|", ">>", ">", "<")
_SHELL_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


@dataclass
class ShellWord:
    text: str
    raw: str
    dynamic: bool = False


@dataclass
class ShellCommand:
    words: list[ShellWord]
    raw: str


class ShellScanError(ValueError):
    """命令无法被静态分析。"""


def scan_shell(command: str) -> list[ShellCommand]:
    """把命令拆成简单命令列表。遇到无法安全分析的结构抛 ShellScanError。"""
    if len(command) > _SHELL_MAX_INPUT:
        raise ShellScanError("命令过长，无法静态分析")
    commands: list[ShellCommand] = []
    words: list[ShellWord] = []
    raw_start = 0
    word_chars: list[str] = []
    raw_chars: list[str] = []
    word_started = False
    dynamic = False
    i = 0
    n = len(command)

    def finish_word() -> None:
        nonlocal word_started, dynamic
        if word_started:
            words.append(ShellWord(text="".join(word_chars), raw="".join(raw_chars), dynamic=dynamic))
        word_started = False
        dynamic = False
        word_chars.clear()
        raw_chars.clear()

    def finish_command() -> None:
        nonlocal raw_start
        finish_word()
        if words:
            commands.append(
                ShellCommand(words=list(words), raw=command[raw_start:i].strip())
            )
        words.clear()
        raw_start = i

    while i < n:
        char = command[i]
        if char == "\\" and i + 1 < n and command[i + 1] == "\n":
            i += 2
            continue
        if char in " \t":
            finish_word()
            i += 1
            continue
        if char == "\r":
            i += 1
            continue
        if char == "\n":
            finish_command()
            i += 1
            continue
        if char == "#" and not word_started:
            while i < n and command[i] != "\n":
                i += 1
            continue
        if not word_started:
            word_started = True
            raw_start = i
        if char == "'":
            j = command.find("'", i + 1)
            if j == -1:
                raise ShellScanError("未闭合的单引号")
            word_chars.append(command[i + 1:j])
            raw_chars.append(command[i:j + 1])
            i = j + 1
            continue
        if char == '"':
            j = i + 1
            segment: list[str] = []
            while j < n and command[j] != '"':
                c = command[j]
                if c == "\\" and j + 1 < n and command[j + 1] in '$`"\\\n':
                    if command[j + 1] != "\n":
                        segment.append(command[j + 1])
                    j += 2
                    continue
                if c == "`" or (c == "$" and j + 1 < n and command[j + 1] in "({"):
                    dynamic = True
                if c == "$" and j + 1 < n and re.match(r"[A-Za-z_0-9@*#?$!{-]", command[j + 1]):
                    dynamic = True
                segment.append(c)
                j += 1
            if j >= n:
                raise ShellScanError("未闭合的双引号")
            word_chars.append("".join(segment))
            raw_chars.append(command[i:j + 1])
            i = j + 1
            continue
        if char == "\\":
            if i + 1 >= n:
                raise ShellScanError("命令以孤立的反斜杠结尾")
            word_chars.append(command[i + 1])
            raw_chars.append(command[i:i + 2])
            i += 2
            continue
        if char == "$":
            nxt = command[i + 1] if i + 1 < n else ""
            if nxt in "({":
                raise ShellScanError("命令替换或子 shell 无法静态分析")
            if nxt == "'":
                raise ShellScanError("ANSI-C 引号无法静态分析")
            if nxt and re.match(r"[A-Za-z_0-9@*#?$!-]", nxt):
                dynamic = True
            word_chars.append(char)
            raw_chars.append(char)
            i += 1
            continue
        if char == "`":
            raise ShellScanError("反引号命令替换无法静态分析")
        if char in "<>":
            finish_word()
            for op in _SHELL_REDIRECTS:
                if command.startswith(op, i):
                    raw_chars.extend(op)
                    i += len(op)
                    break
            else:
                raw_chars.append(char)
                i += 1
            word_started = True
            continue
        if char == "&" and i + 1 < n and command[i + 1] == ">":
            finish_word()
            op = "&>>" if command.startswith("&>>", i) else "&>"
            raw_chars.extend(op)
            word_started = True
            i += len(op)
            continue
        if char in ";&|()":
            finish_command()
            matched = False
            for op in _SHELL_OPERATORS:
                if command.startswith(op, i):
                    i += len(op)
                    matched = True
                    break
            if not matched:
                i += 1
            raw_start = i
            continue
        if char == "{" and not word_started:
            raise ShellScanError("花括号分组无法静态分析")
        word_chars.append(char)
        raw_chars.append(char)
        i += 1
    finish_command()
    return commands


def _command_name(words: list[ShellWord]) -> tuple[str, int]:
    index = 0
    while index < len(words):
        text = words[index].text
        if text in _SHELL_PRECOMMANDS:
            index += 1
            while index < len(words) and words[index].text.startswith("-"):
                index += 1
            continue
        break
    return (words[index].text if index < len(words) else ""), index


def _command_operands(words: list[ShellWord], start: int) -> list[ShellWord]:
    operands: list[ShellWord] = []
    end_of_options = False
    for word in words[start + 1:]:
        if not end_of_options:
            if word.text == "--":
                end_of_options = True
                continue
            if word.text.startswith("-") and word.text != "-":
                continue
        operands.append(word)
    return operands


def _resolve_command_path(value: str, cwd: Path) -> Path | None:
    if not value or value == "-":
        return None
    text = value
    if text == "~" or text.startswith("~/") or text.startswith("~\\"):
        text = str(Path.home()) + text[1:]
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = cwd / candidate
    try:
        return candidate.resolve(strict=False)
    except OSError:
        return None


def analyze_shell(command: str, workspace: Workspace, cwd: Path | None = None) -> tuple[list[str], list[str]]:
    """返回 (命令列表, 目录参数列表)，均为解析后的字符串。无法分析时抛 ShellScanError。"""
    commands = scan_shell(command)
    if not commands:
        return [], []
    base = cwd or workspace.root
    names: list[str] = []
    directories: list[str] = []
    for item in commands:
        words = item.words
        if not words:
            continue
        if all(_SHELL_ASSIGNMENT_RE.match(word.text) for word in words):
            continue
        name, index = _command_name(words)
        if not name:
            raise ShellScanError("无法确定命令名")
        names.append(name)
        if name in _SHELL_KEYWORDS:
            raise ShellScanError(f"复合命令关键字 '{name}' 无法静态分析")
        if name in _SHELL_DYNAMIC_BUILTINS:
            raise ShellScanError(f"'{name}' 会动态执行命令，无法静态分析")
        if name in _SHELL_DECLARATIONS:
            continue
        for word in words:
            if word.dynamic:
                raise ShellScanError("命令包含动态展开的变量，无法静态分析")
        if name in _SHELL_CWD_COMMANDS:
            for operand in _command_operands(words, index):
                resolved = _resolve_command_path(operand.text, base)
                if resolved is not None:
                    directories.append(str(resolved))
    return names, directories


# ---------------------------------------------------------------------------
# 危险命令识别
# ---------------------------------------------------------------------------

_DENY_PATTERNS: list[tuple[str, str]] = [
    (r"\brm\s+-[a-z]*[rf][a-z]*\s+(/|~|[a-z]:[\\/])", "删除根目录或用户目录"),
    (r"\b(del|erase)\b.*(/s|/f)\b.*([a-z]:[\\/]|%userprofile%|%systemdrive%)", "删除系统目录"),
    (r"\bformat\s+[a-z]:", "格式化磁盘"),
    (r"\b(mkfs|diskpart)\b", "磁盘分区操作"),
    (r"\bdd\b.*\bof\s*=\s*/dev/", "直接写块设备"),
    (r"\b(shutdown|reboot|halt|poweroff)\b", "关机或重启"),
    (r"\breg\s+delete\s+hklm", "删除系统注册表"),
    (r"\bbcdedit\b", "修改启动配置"),
    (r"\bvssadmin\s+delete", "删除卷影副本"),
    (r"\bcipher\s+/w", "擦除磁盘空闲空间"),
    (r"remove-item\b.*-recurse.*-force\s+([a-z]:[\\/]|/)", "递归删除根目录"),
    (r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", "fork bomb"),
    (r"\b(chmod|chown)\s+-r\s+.*\s+/(\s|$)", "递归修改根目录权限"),
]

_HIGH_RISK_PATTERNS: list[tuple[str, str]] = [
    (r"\brm\s+-[a-z]*[rf][a-z]*\s+", "递归或强制删除"),
    (r"\bcurl\b.*\|\s*(sh|bash)\b", "从网络下载并直接执行脚本"),
    (r"\bwget\b.*\|\s*(sh|bash)\b", "从网络下载并直接执行脚本"),
    (r"\bpowershell\b.*\s-(enc|encodedcommand)\b", "执行编码后的 PowerShell"),
    (r"\b(iex|invoke-expression)\b", "动态执行表达式"),
    (r"\b(rm|del|erase|remove-item)\b.*(recurse|/s)\b", "递归删除"),
    (r"\bgit\s+clean\b.*-[a-z]*[fdx]", "清理未跟踪文件"),
]

_OUTSIDE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z]:[\\/][^\s\"'|&;<>]+|\\\\[^\s\"'|&;<>]+)"
)
_CD_OUTSIDE_RE = re.compile(
    r"(^|[;&|]\s*)(cd|chdir|pushd|popd|set-location|push-location)\s+"
    r"(\.\.|[A-Za-z]:[\\/]|/)",
    re.IGNORECASE,
)


def _cd_outside(command: str, workspace: Workspace) -> str:
    """检查 cd 目标是否越界。项目根模式下工作区内的绝对路径是合法的。"""
    for match in _CD_OUTSIDE_RE.finditer(command):
        rest = command[match.end():].strip()
        target = rest.split()[0].strip("\"'") if rest else ""
        if not target:
            return "命令试图切换到工作区外的目录"
        if target.startswith(".."):
            return "命令试图切换到工作区外的目录"
        resolved = Path(target).expanduser().resolve(strict=False)
        if not workspace.contains(resolved):
            return f"命令试图切换到工作区外的目录: {target}"
        if workspace.is_readonly(resolved):
            return f"命令试图进入只读区: {target}"
    return ""


def _outside_absolute_paths(command: str, workspace: Workspace) -> list[str]:
    found: list[str] = []
    for match in _OUTSIDE_PATH_RE.finditer(command):
        raw = match.group(1)
        try:
            resolved = Path(raw).expanduser().resolve(strict=False)
        except Exception:
            continue
        if not workspace.contains(resolved):
            found.append(raw)
    return found


def _readonly_targets(command: str, workspace: Workspace) -> list[str]:
    """命令里指向只读区的路径。项目根模式下这些命令会改写内核，直接拒绝。"""
    if not workspace.is_project_root:
        return []
    hits: list[str] = []
    for match in _OUTSIDE_PATH_RE.finditer(command):
        try:
            resolved = Path(match.group(1)).expanduser().resolve(strict=False)
        except Exception:
            continue
        if workspace.is_readonly(resolved):
            hits.append(match.group(1))
    return hits


# 可能写盘、改权限或执行代码的命令。出现在只读区命令里一律拒绝。
_MUTATING_COMMAND_RE = re.compile(
    r"\b(python|python3|node|npm|npx|pnpm|yarn|pip|git|sed|perl|ruby|"
    r"tee|cp|mv|rm|del|erase|copy|xcopy|robocopy|chmod|chown|attrib|"
    r"touch|truncate|dd|patch|apply_patch|write_file|"
    r"remove-item|set-content|add-content|out-file|new-item|"
    r"invoke-expression|iex|start-process)\b",
    re.IGNORECASE,
)
# 输出重定向：cat a.py > b 会把只读区内容写出去，也算写盘
_REDIRECT_RE = re.compile(r"(?<![0-9&])>{1,2}(?!&)")
# 只读区里允许的命令：纯查看，不会写盘。
_READONLY_SAFE_COMMANDS = re.compile(
    r"^\s*(cat|type|head|tail|less|more|grep|rg|findstr|wc|diff|nl|"
    r"ls|dir|stat|file|md5sum|sha1sum|sha256sum|echo)\b",
    re.IGNORECASE,
)


def _touched_readonly(command: str, workspace: Workspace, cwd: Path | None) -> set[str]:
    """命令里出现的只读区文件（绝对路径或相对 cwd 的路径）。"""
    hits: set[str] = set()
    base = cwd or workspace.root
    for token in re.findall(r"[^\s\"'|&;<>]+", command):
        candidate = token.strip()
        if not candidate or candidate.startswith("-"):
            continue
        try:
            resolved = Path(candidate).expanduser()
            if not resolved.is_absolute():
                resolved = base / resolved
            resolved = resolved.resolve(strict=False)
        except Exception:
            continue
        if workspace.is_readonly(resolved):
            hits.add(candidate)
    return hits


def command_risk(
    command: str, workspace: Workspace, cwd: Path | None = None
) -> tuple[str, str]:
    """返回 (normal|high|deny, 原因)。"""
    normalized = " ".join(command.strip().split())

    for pattern, reason in _DENY_PATTERNS:
        if re.search(pattern, normalized, re.IGNORECASE):
            return "deny", reason

    outside = _outside_absolute_paths(normalized, workspace)
    if outside:
        return "deny", f"命令引用了工作区外的路径: {outside[0]}"

    readonly = _readonly_targets(normalized, workspace)
    if readonly:
        # 只读区文件可以看，但不能被写盘或执行的命令碰到
        if _MUTATING_COMMAND_RE.search(normalized) or _REDIRECT_RE.search(normalized):
            return "deny", f"只读区文件不允许被修改: {readonly[0]}"
        if _READONLY_SAFE_COMMANDS.match(normalized) is None:
            return "deny", f"只读区文件只能读，命令不在白名单内: {readonly[0]}"

    cd_problem = _cd_outside(normalized, workspace)
    if cd_problem:
        return "deny", cd_problem

    try:
        _, directories = analyze_shell(command, workspace, cwd)
    except ShellScanError as exc:
        return "deny", f"命令无法静态分析：{exc}"

    for directory in directories:
        if not workspace.contains(directory):
            return "deny", f"命令试图切换到工作区外的目录: {directory}"
        if workspace.is_readonly(Path(directory).resolve(strict=False)):
            return "deny", f"命令试图进入只读区: {directory}"

    for pattern, reason in _HIGH_RISK_PATTERNS:
        if re.search(pattern, normalized, re.IGNORECASE):
            return "high", reason

    # 相对路径形式的只读区文件（绝对路径已在上面拦过）
    if workspace.is_project_root:
        touched = _touched_readonly(normalized, workspace, cwd)
        if touched:
            first = next(iter(touched))
            if _MUTATING_COMMAND_RE.search(normalized) or _REDIRECT_RE.search(normalized):
                return "deny", f"只读区文件不允许被修改: {first}"
            if _READONLY_SAFE_COMMANDS.match(normalized) is None:
                return "deny", f"只读区文件只能读，命令不在白名单内: {first}"

    return "normal", ""


# ---------------------------------------------------------------------------
# 工具实现
# ---------------------------------------------------------------------------


def _as_int(value: object, default: int | None = None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class _CtxLock:
    """ctx.lock(...) 的上下文管理器：释放 token；run.resources 保留本次用过的资源键。"""

    def __init__(self, ctx, token, run, resource):
        self._ctx = ctx
        self.token = token
        self._run = run
        self._resource = resource

    def __enter__(self):
        return self.token

    def __exit__(self, exc_type, exc, tb):
        self.token.release()
        return False


class WorkspaceToolContext:
    def __init__(
        self,
        vault_dir: Path,
        permission: ToolPermission,
        workspace: Workspace | None = None,
        allowed_tools: tuple[str, ...] | None = None,
        session_id: str = "",
        task_id: str = "",
        *,
        on_progress: Callable[[dict], None] | None = None,
        registry=None,
        ledger=None,
        locks=None,
        ledger_enabled: bool | None = None,
    ):
        self.vault_dir = Path(vault_dir)
        self.workspace = workspace or Workspace()
        self.permission = permission
        self.session_id = session_id
        self.task_id = task_id
        self.allowed_tools = (
            set(allowed_tools) if allowed_tools is not None else None
        )
        self.results: list[dict] = []
        self.errors: list[str] = []
        self.cwd: Path = self.workspace.root
        # --- 工具运行时 v2（docs/tool-library-spec.md）---
        self.on_progress = on_progress
        self._registry = registry
        self._ledger = ledger
        self._locks = locks
        self._ledger_enabled = ledger_enabled
        self._run: tool_runtime.ActiveRun | None = None
        self.logs: list[str] = []
        # execute_one 内复用一次插件清单扫描（_spec_for → _execute_plugin_tool）
        self._prefetched_entry = None

    # ---- 运行时单例（惰性取，测试可覆写 reset_runtime）----

    @property
    def registry(self):
        return self._registry if self._registry is not None else tool_runtime.get_registry()

    @property
    def locks(self):
        return self._locks if self._locks is not None else tool_runtime.get_locks()

    @property
    def ledger(self):
        if self._ledger is not None:
            return self._ledger
        if self._ledger_enabled is False:
            return None
        if self._ledger_enabled is True or self.session_id:
            return tool_runtime.get_ledger()
        return None

    # ---- ctx v2 属性 / 方法 ----

    @property
    def run_id(self) -> str:
        return self._run.run_id if self._run is not None else ""

    @property
    def deadline_at(self) -> float | None:
        """本次调用的截止时间（UNIX epoch 秒）；没有活动 run 返回 None。"""
        run = self._run
        if run is None or not run.deadline_mono:
            return None
        return time.time() + run.remaining_ms() / 1000.0

    @property
    def timeout_ms(self) -> int:
        return int(self._run.timeout_ms) if self._run is not None else 0

    def remaining_ms(self) -> int | None:
        """剩余毫秒；没有活动 run 返回 None。"""
        if self._run is None:
            return None
        return self._run.remaining_ms()

    def check_abort(self) -> None:
        """预算耗尽 / run 取消 / deadline / 任务或全局 Esc 任一成立就抛对应异常。"""
        run = self._run
        if run is None:
            import cortexia_abort
            ctx_base = cortexia_abort.Aborted
            try:
                cortexia_abort.check(self.task_id or None)
            except ctx_base as exc:
                raise tool_runtime.ToolAborted(str(exc)) from exc
            return
        if run.budget_exceeded:
            name = run.budget_exceeded
            raise tool_runtime.ToolBudgetExceeded(
                name, used=run.budgets.used.get(name), limit=run.budgets.limit(name))
        if run.cancel_event.is_set():
            if run.cancel_kind == "timeout":
                raise tool_runtime.ToolTimeout(
                    f"{run.tool} 超过超时上限 {run.timeout_ms}ms（run {run.run_id}）")
            raise tool_runtime.ToolAborted(
                f"操作已取消（{run.cancel_source or '任务取消'}）")
        if run.expired():
            run.mark_cancel("timeout", "deadline")
            raise tool_runtime.ToolTimeout(
                f"{run.tool} 超过超时上限 {run.timeout_ms}ms（run {run.run_id}）")
        import cortexia_abort
        try:
            cortexia_abort.check(self.task_id or None)
        except cortexia_abort.Aborted as exc:
            raise tool_runtime.ToolAborted(str(exc)) from exc

    def progress(self, phase: str, message: str = "", current=None,
                 total=None, **detail) -> bool:
        """节流后的进度上报：phase 变化立即发，其余 500ms 一次；无事件出口时 no-op。"""
        run = self._run
        if run is None:
            return False
        force = bool(detail.pop("force", False))
        now = time.monotonic()
        phase = str(phase or run.phase or "")
        try:
            cur = int(current) if current is not None else run.current
        except (TypeError, ValueError):
            cur = run.current
        try:
            tot = int(total) if total is not None else run.total
        except (TypeError, ValueError):
            tot = run.total
        phase_changed = phase != run.phase
        first = run.progress_events == 0
        if not (phase_changed or first or force):
            if (now - run.last_progress_mono) * 1000.0 < tool_runtime.PROGRESS_THROTTLE_MS:
                # 被节流也更新状态，/activity 读到的仍是最新值
                if message:
                    run.message = str(message)[:300]
                run.current = cur
                run.total = tot
                return False
        run.phase = phase
        if message:
            run.message = str(message)[:300]
        run.current = cur
        run.total = tot
        run.last_progress_mono = now
        run.progress_events += 1
        pct = round(cur / tot, 3) if (cur is not None and tot) else None
        event = {
            "type": "tool_progress",
            "run_id": run.run_id,
            "tool": run.tool,
            "task_id": run.task_id or self.task_id,
            "session_id": run.session_id or self.session_id,
            "phase": run.phase,
            "message": run.message,
            "current": run.current,
            "total": run.total,
            "pct": pct,
            "detail": detail,
            "ts": tool_runtime.iso_now(),
        }
        cb = self.on_progress
        if cb is not None:
            try:
                cb(event)
            except Exception:
                pass
        return True

    def budget(self, name: str, limit: int | None = None):
        """预算计数器：.tick(n=1) 累计，超限抛 ToolBudgetExceeded。"""
        run = self._run
        if run is None:
            return tool_runtime.BudgetCounter(tool_runtime.Budgets(), name, limit=limit)
        if limit is None and run.budgets.limit(name) is None:
            cfg = tool_runtime.runtime_config(self.vault_dir).get("budgets")
            if isinstance(cfg, dict) and name in cfg:
                try:
                    run.budgets.limits[name] = int(cfg[name])
                except (TypeError, ValueError):
                    pass
        return tool_runtime.BudgetCounter(run.budgets, name, limit=limit, run=run)

    def log(self, message: str) -> str:
        """追加一行运行日志到 .cortexia/tool_logs/<run_id>.log，best-effort。"""
        line = f"{tool_runtime.iso_now()} {str(message)[:2000]}"
        self.logs.append(line)
        run = self._run
        if run is None:
            return line
        if not (self.session_id or self._ledger is not None or self._ledger_enabled):
            return line
        try:
            path = Path(self.vault_dir) / ".cortexia" / "tool_logs" / f"{run.run_id}.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass
        return line

    def lock(self, resource: str, mode: str = "exclusive", timeout_s: float = 5.0):
        """资源锁上下文管理器；拿不到抛 ResourceBusy（框架映射 BUSY）。"""
        run = self._run
        token = self.locks.acquire(
            resource, mode=mode, timeout_s=timeout_s,
            run_id=run.run_id if run else "",
            tool=run.tool if run else "",
        )
        if run is not None and str(resource) not in run.resources:
            run.resources.append(str(resource))
        return _CtxLock(self, token, run, str(resource))

    def add_artifact(self, path_or_id, kind: str = "file", **extra) -> dict:
        item = {"kind": kind, "path": str(path_or_id)}
        item.update(extra)
        if self._run is not None:
            self._run.artifacts.append(item)
        return item

    def check_permission(self, action: str, resource: str, details: dict | None = None,
                         risk: str = "normal"):
        """包一层 permission.check：等待人工审批期间暂停 deadline。"""
        run = self._run
        if run is not None:
            run.pause_deadline()
        try:
            return self.permission.check(action, resource, details or {}, risk)
        finally:
            if run is not None:
                run.resume_deadline()

    # ---- 生命周期 ----

    def _spec_for(self, tool_name: str) -> dict:
        self._prefetched_entry = None
        if tool_name in WORKSPACE_TOOL_FUNCTIONS:
            return tool_runtime.resolve_tool_spec(tool_name)
        entry = None
        try:
            from cortexia_plugins import plugin_tools
            entry = plugin_tools().get(tool_name)
        except Exception:
            entry = None
        if entry is not None:
            plugin, tool = entry
            self._prefetched_entry = (tool_name, entry)
            return tool_runtime.resolve_tool_spec(tool_name, tool, plugin.name)
        return tool_runtime.effective_spec({}, tool=tool_name, risk="normal")

    def _resolve_timeout(self, tool_name: str, spec: dict, tool_input: dict) -> int:
        try:
            timeout_ms = int(spec.get("timeout_ms") or 120_000)
        except (TypeError, ValueError):
            timeout_ms = 120_000
        cfg = tool_runtime.runtime_config(self.vault_dir)
        overrides = cfg.get("timeout_ms")
        if isinstance(overrides, dict):
            val = overrides.get(tool_name)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                timeout_ms = int(val)
        if isinstance(tool_input, dict):
            val = tool_input.get("timeout_ms")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                timeout_ms = min(timeout_ms, int(val))
        if not spec.get("long_running"):
            timeout_ms = min(timeout_ms, tool_runtime.MAX_SYNC_TIMEOUT_MS)
        return max(1, timeout_ms)

    def execute_one(self, tool_name: str, tool_input: dict) -> dict:
        started = time.monotonic()
        spec = self._spec_for(tool_name)
        run = tool_runtime.ActiveRun(
            run_id=tool_runtime.new_run_id(),
            tool=tool_name,
            session_id=self.session_id,
            task_id=self.task_id,
            risk=str(spec.get("risk") or "normal"),
            effect=str(spec.get("effect") or "write"),
            timeout_ms=self._resolve_timeout(tool_name, spec, tool_input),
            budgets=tool_runtime.Budgets(spec.get("limits")),
        )
        run.deadline_mono = time.monotonic() + run.timeout_ms / 1000.0
        prev_run = self._run
        self._run = run
        self.registry.start(run)
        # 记忆-动作绑定（Phase 2）：工具执行前按记忆约束检查、或补默认值。
        # 任何异常都当无绑定，绝不阻断工具主流程（除非绑定显式 block）。
        binding: dict = {}
        try:
            import cortexia_memory_bindings as _bindings

            binding = _bindings.precheck(tool_name, tool_input) or {}
            if binding.get("action") == "default":
                tool_input = dict(tool_input)
                tool_input[binding["param"]] = binding["value"]
        except Exception:
            binding = {}
        try:
            while True:
                if binding.get("action") == "block":
                    raw = {"error": binding.get("message"),
                           "denied": True,
                           "error_code": "MEMORY_CONSTRAINT",
                           "memory_binding": binding}
                else:
                    raw = self._invoke_tool(tool_name, tool_input)
                duration_ms = int((time.monotonic() - started) * 1000)
                budget = (run.budgets.snapshot()
                          if (run.budgets.used or run.budgets.limits) else None)
                result = tool_runtime.normalize_result(
                    raw, tool=tool_name, risk=run.risk, spec=spec,
                    run_id=run.run_id, duration_ms=duration_ms,
                    ctx_artifacts=run.artifacts, budget=budget)
                if (binding.get("action") in ("warn", "default")
                        and isinstance(result, dict)):
                    result.setdefault("memory_binding_warning", binding.get("message", ""))
                meta = result.get(tool_runtime.META_KEY) or {}
                status = meta.get("status")
                timed_out = run.cancel_kind == "timeout" or run.expired()
                if timed_out and status in ("success", "partial"):
                    result = self._mark_control(result, run, "timeout", "TIMEOUT",
                                                f"{tool_name} 超过超时上限 "
                                                f"{run.timeout_ms}ms（run {run.run_id}）")
                elif (status == "success" and run.cancel_event.is_set()
                      and run.cancel_kind == "abort"
                      and spec.get("v2_declared") and spec.get("cancelable", True)):
                    result = self._mark_control(result, run, "aborted", "ABORTED",
                                                f"操作已取消（{run.cancel_source or '任务取消'}）")
                if not self._should_auto_retry(result, run, spec):
                    break
                self.progress(
                    "retry",
                    f"{tool_name} 遇到 {result.get('error_code')}，准备自动重试一次",
                    run.retries + 1, 1, error_code=result.get("error_code"))
                wait_exc = self._wait_retry_delay(run, tool_runtime.AUTO_RETRY_DELAY_MS / 1000.0)
                if wait_exc is not None:
                    if isinstance(wait_exc, tool_runtime.ToolTimeout):
                        result = self._mark_control(result, run, "timeout", "TIMEOUT",
                                                    str(wait_exc))
                    elif isinstance(wait_exc, tool_runtime.ToolBudgetExceeded):
                        result = self._mark_control(result, run, "budget_exceeded",
                                                    "BUDGET_EXCEEDED", str(wait_exc))
                    else:
                        result = self._mark_control(result, run, "aborted", "ABORTED",
                                                    str(wait_exc))
                    break
                run.retries += 1
        finally:
            self._run = prev_run
            self.registry.finish(run.run_id)

        try:
            import cortexia_experience
            result = cortexia_experience.attach(
                self.session_id, tool_name, tool_input, result)
        except Exception:
            pass

        duration_ms = int((time.monotonic() - started) * 1000)
        self._write_ledger(run, tool_name, tool_input, spec, result, duration_ms)
        self.results.append({"tool": tool_name, "input": tool_input, "result": result})
        if result.get("error") or result.get("ok") is False:
            if result.get("error"):
                self.errors.append(f"{tool_name}: {str(result['error'])[:300]}")
        return result

    def _should_auto_retry(self, result: dict, run, spec: dict) -> bool:
        """幂等工具遇到可重试的并发/外部错误时最多自动重试 1 次（1 秒后，deadline 内）。"""
        if run.retries >= 1 or not spec.get("idempotent"):
            return False
        if result.get("aborted") or run.cancel_event.is_set() or run.expired():
            return False
        code = str(result.get("error_code") or "")
        if code not in tool_runtime.AUTO_RETRY_ERROR_CODES:
            return False
        meta = result.get(tool_runtime.META_KEY) or {}
        if meta.get("status") not in ("failed", "timeout"):
            return False
        rem = run.remaining_ms()
        return rem is None or rem > tool_runtime.AUTO_RETRY_DELAY_MS + 100

    def _wait_retry_delay(self, run, delay_s: float):
        """重试前等待，期间可被取消 / 超时打断；返回打断的异常或 None。"""
        end = time.monotonic() + max(0.0, delay_s)
        while True:
            try:
                self.check_abort()
            except (tool_runtime.ToolAborted, tool_runtime.ToolTimeout,
                    tool_runtime.ToolBudgetExceeded) as exc:
                return exc
            left = end - time.monotonic()
            if left <= 0:
                return None
            time.sleep(min(0.05, left))

    def _mark_control(self, result: dict, run, status: str, code: str,
                      message: str) -> dict:
        out = dict(result)
        out["ok"] = False
        out["error"] = message
        out["error_code"] = code
        if status == "aborted":
            out["aborted"] = True
        meta = dict(out.get(tool_runtime.META_KEY) or {})
        meta["status"] = status
        meta["summary"] = message[:200]
        meta["error"] = {**tool_runtime.error_info(code), "reason": message}
        meta["spec_version"] = max(tool_runtime.SPEC_VERSION,
                                   int(meta.get("spec_version") or 1))
        out[tool_runtime.META_KEY] = meta
        return out

    def _invoke_tool(self, tool_name: str, tool_input: dict) -> dict:
        if (
            self.allowed_tools is not None
            and tool_name not in self.allowed_tools
        ):
            return {
                "error": f"工具未对本次请求开放: {tool_name}",
                "denied": True,
                "error_code": "DENIED",
            }
        func = WORKSPACE_TOOL_FUNCTIONS.get(tool_name)
        if func is None:
            return self._execute_plugin_tool(tool_name, tool_input)
        try:
            self.check_abort()
            return func(tool_input, self)
        except tool_runtime.ToolAborted as exc:
            return {"error": str(exc), "aborted": True, "error_code": "ABORTED"}
        except tool_runtime.ToolTimeout as exc:
            return {"error": str(exc), "error_code": "TIMEOUT"}
        except tool_runtime.ToolBudgetExceeded as exc:
            return {"error": str(exc), "error_code": "BUDGET_EXCEEDED"}
        except tool_runtime.ResourceBusy as exc:
            return {
                "error": str(exc),
                "error_code": "BUSY",
                "resource": exc.resource,
                "holder_run_id": exc.holder_run_id,
                "holder_tool": exc.holder_tool,
            }
        except PermissionDenied as exc:
            return {"error": str(exc), "denied": True, "error_code": "DENIED"}
        except WorkspaceViolation as exc:
            return {"error": str(exc), "denied": True, "error_code": "PATH_ESCAPE"}
        except Exception as exc:
            import cortexia_abort
            if isinstance(exc, cortexia_abort.Aborted):
                return {"error": str(exc), "aborted": True, "error_code": "ABORTED"}
            if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
                return {"error": f"{tool_name} 超时: {exc}", "error_code": "TIMEOUT"}
            return {"error": f"{tool_name} 执行失败: {exc}", "error_code": "INTERNAL"}

    def _write_ledger(self, run, tool_name: str, tool_input: dict, spec: dict,
                      result: dict, duration_ms: int) -> None:
        ledger = self.ledger
        if ledger is None:
            return
        try:
            meta = result.get(tool_runtime.META_KEY) or {}
            undo = meta.get("undo") if isinstance(meta.get("undo"), dict) else None
            evidence = meta.get("evidence")
            if isinstance(evidence, list) and evidence:
                evidence_ok = all(
                    bool(e.get("ok")) for e in evidence if isinstance(e, dict))
            else:
                evidence_ok = None
            entry = {
                "ts": tool_runtime.iso_now(),
                "run_id": run.run_id,
                "session": self.session_id,
                "task_id": self.task_id,
                "tool": tool_name,
                "plugin": spec.get("plugin") or "",
                "risk": spec.get("risk") or run.risk,
                "effect": spec.get("effect") or run.effect,
                "args_digest": tool_runtime.args_digest(tool_input),
                "args_keys": tool_runtime.args_keys(tool_input),
                "args": tool_runtime.redact_args_preview(tool_input),
                "status": meta.get("status") or "",
                "error_code": str(result.get("error_code") or ""),
                "duration_ms": duration_ms,
                "progress_events": run.progress_events,
                "retries": int(getattr(run, "retries", 0) or 0),
                "evidence_ok": evidence_ok,
                "undo_token": str((undo or {}).get("token") or ""),
                "restore_tool": str((undo or {}).get("restore_tool") or ""),
                "undo_kind": str((undo or {}).get("kind") or ""),
                "resource": run.resources[0] if run.resources else "",
                "aborted": bool(result.get("aborted")),
                "timeout_ms": run.timeout_ms,
            }
            ledger.append(entry)
        except Exception:
            pass

    def _execute_plugin_tool(self, tool_name: str, tool_input: dict) -> dict:
        """插件工具分发。权限由框架层按 manifest 声明的 risk 统一执行。"""
        from cortexia_plugins import execute_plugin_tool, plugin_tools

        prefetched = self._prefetched_entry
        self._prefetched_entry = None
        if prefetched is not None and prefetched[0] == tool_name:
            entry = prefetched[1]
        else:
            entry = plugin_tools().get(tool_name)
        if entry is None:
            return {"error": f"未知工具: {tool_name}", "error_code": "NOT_FOUND"}
        plugin, tool = entry

        details = {
            "plugin": plugin.name,
            "tool": tool_name,
            "args": tool_input,
            "risk_reason": f"插件 {plugin.name} 的工具 {tool_name}",
        }
        # 审批弹窗优先读 command / preview，把最有信息量的参数放进去
        if "code" in tool_input:
            details["command"] = f"脚本（{len(str(tool_input['code']))} 字符）"
            details["preview"] = str(tool_input["code"])[:2000]
        elif "command" in tool_input:
            details["command"] = str(tool_input["command"])[:2000]
        elif "text" in tool_input:
            details["command"] = str(tool_input["text"])[:500]
        elif "x" in tool_input and "y" in tool_input:
            details["command"] = f"({tool_input.get('x')}, {tool_input.get('y')})"
        else:
            details["command"] = json.dumps(tool_input, ensure_ascii=False)[:500]

        try:
            self.check_permission(tool_name, plugin.name, details, tool.risk)
        except PermissionDenied as exc:
            return {"error": str(exc), "denied": True, "error_code": "DENIED"}
        except Exception as exc:
            import cortexia_abort
            if isinstance(exc, cortexia_abort.Aborted):
                return {"error": str(exc), "aborted": True, "error_code": "ABORTED"}
            raise

        import cortexia_abort
        try:
            self.check_abort()
        except cortexia_abort.Aborted as exc:
            return {"error": str(exc), "aborted": True, "error_code": "ABORTED"}

        return execute_plugin_tool(tool_name, tool_input, self)

    def summary(self) -> str:
        if not self.results:
            return "没有执行任何工具。"

        lines = ["[工作区工具执行结果]"]
        for index, record in enumerate(self.results, 1):
            tool = record["tool"]
            result = record["result"]
            if "error" in result:
                lines.append(f"{index}. {tool} -> 失败: {result['error'][:400]}")
                continue
            if tool == "read_file":
                lines.append(
                    f"{index}. read_file({result.get('path', '?')}) -> "
                    f"{result.get('line_count', 0)} 行"
                )
                content = result.get("content", "")
                if content:
                    lines.append(f"   内容:\n{content[:1500]}")
            elif tool == "write_file":
                lines.append(
                    f"{index}. write_file({result.get('path', '?')}) -> "
                    f"写入 {result.get('bytes', 0)} 字节"
                )
            elif tool == "execute_command":
                lines.append(
                    f"{index}. execute_command -> exit_code={result.get('exit_code')}"
                )
                stdout = result.get("stdout", "")
                stderr = result.get("stderr", "")
                if stdout:
                    lines.append(f"   stdout:\n{stdout[:1200]}")
                if stderr:
                    lines.append(f"   stderr:\n{stderr[:800]}")
            elif tool == "list_dir":
                lines.append(
                    f"{index}. list_dir({result.get('path', '?')}) -> "
                    f"{result.get('count', 0)} 项"
                )
                for entry in result.get("entries", [])[:100]:
                    lines.append(
                        f"   {entry['type']:<7} {entry['path']}  ({entry['size']} 字节)"
                    )
            elif tool == "glob_files":
                lines.append(
                    f"{index}. glob_files({result.get('pattern', '?')}) -> "
                    f"{result.get('count', 0)} 个文件"
                )
                for path in result.get("files", [])[:100]:
                    lines.append(f"   {path}")
            elif tool == "grep_search":
                lines.append(
                    f"{index}. grep_search(backend={result.get('backend')}) -> "
                    f"{result.get('count', 0)} 处命中"
                )
                for match in result.get("matches", [])[:50]:
                    lines.append(f"   {match['path']}:{match['line']}: {match['text'][:200]}")
            elif tool == "apply_patch":
                lines.append(
                    f"{index}. apply_patch -> {result.get('summary', '')}"
                )
                for file in result.get("files", [])[:50]:
                    lines.append(
                        f"   {file.get('status', '?')[0].upper()} {file.get('file', '?')} "
                        f"(+{file.get('additions', 0)}/-{file.get('deletions', 0)})"
                    )
            if result.get("warnings"):
                for warning in result["warnings"]:
                    lines.append(f"   warning: {warning[:300]}")
        if self.errors:
            lines.append(f"\n错误: {len(self.errors)} 个")
        return "\n".join(lines)


def tool_read_file(args: dict, ctx: WorkspaceToolContext) -> dict:
    path = args.get("path")
    target = ctx.workspace.resolve(path, must_exist=True)
    relative = ctx.workspace.relative(target)

    size = target.stat().st_size
    if size > MAX_READ_BYTES:
        return {
            "error": f"文件过大（{size} 字节），上限 {MAX_READ_BYTES} 字节",
            "error_code": "TOO_LARGE",
            "ok": False,
        }

    ctx.check_permission(
        "read_file",
        relative,
        {"path": relative, "size": size},
    )

    try:
        raw = target.read_bytes()
    except Exception as exc:
        return {"error": f"读取失败: {exc}", "error_code": "INTERNAL", "ok": False}

    detect_binary = args.get("detect_binary") is not False
    if detect_binary and b"\x00" in raw[:BINARY_PROBE_BYTES]:
        return {
            "error": (
                f"{relative} 看起来是二进制文件，无法按文本读取。"
                "如需查看请用 execute_command 运行合适工具。"
            ),
            "error_code": "BINARY",
            "ok": False,
        }

    text, encoding, warnings = _decode_text(raw, args.get("encoding"))
    if text is None:
        return {
            "error": (
                f"无法可靠解码 {relative}（{encoding}）。"
                "请用 encoding 参数指定正确编码（如 gbk / gb18030 / utf-8-sig），"
                "或确认文件是否损坏。"
            ),
            "error_code": "ENCODING",
            "ok": False,
        }

    lines = text.splitlines()
    offset = max(1, _as_int(args.get("offset"), 1) or 1)
    limit = _as_int(args.get("limit"), 2000) or 2000
    limit = max(1, min(limit, 2000))

    if offset > len(lines) + 1:
        return {
            "error": (
                f"offset={offset} 超出文件总行数 {len(lines)}。"
                f"请使用 1 到 {len(lines)} 之间的 offset。"
            ),
            "error_code": "OUT_OF_RANGE",
            "ok": False,
        }

    selected = lines[offset - 1 : offset - 1 + limit]
    show_numbers = args.get("show_line_numbers") is True
    if show_numbers:
        content = "\n".join(
            f"{offset + index:>6}\t{line}" for index, line in enumerate(selected)
        )
    else:
        content = "\n".join(selected)

    has_more = offset - 1 + len(selected) < len(lines)
    result = {
        "path": relative,
        "content": content,
        "line_start": offset,
        "line_count": len(selected),
        "total_lines": len(lines),
        "truncated": offset - 1 + limit < len(lines),
        "ok": True,
        "encoding": encoding,
        "has_more": has_more,
        "next_offset": offset + len(selected) if has_more else None,
    }
    if warnings:
        result["warnings"] = warnings
    return result


def _decode_text(raw: bytes, requested: object) -> tuple[str | None, str, list[str]]:
    """按契约 6.1.1 判定编码。返回 (text, encoding, warnings)，失败时 text 为 None。"""
    warnings: list[str] = []

    if isinstance(requested, str) and requested.strip() and requested.strip() != "utf-8":
        encoding = requested.strip()
        try:
            return raw.decode(encoding, errors="strict"), encoding, warnings
        except (UnicodeDecodeError, LookupError):
            return None, encoding, warnings

    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig", errors="strict"), "utf-8-sig", warnings
        except UnicodeDecodeError:
            return None, "utf-8-sig", warnings

    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        try:
            return raw.decode("utf-16", errors="strict"), "utf-16", warnings
        except UnicodeDecodeError:
            return None, "utf-16", warnings

    try:
        return raw.decode("utf-8", errors="strict"), "utf-8", warnings
    except UnicodeDecodeError:
        pass

    try:
        text = raw.decode("gb18030", errors="strict")
    except UnicodeDecodeError:
        return None, "gb18030", warnings

    if "\ufffd" in text:
        return None, "gb18030", warnings
    controls = sum(
        1
        for char in text
        if (ord(char) < 0x20 and char not in "\t\n\r")
        or 0x7F <= ord(char) <= 0x9F
    )
    ratio = controls / len(text) if text else 0.0
    if ratio > GB18030_CONTROL_RATIO:
        return None, "gb18030", warnings

    warnings.append(
        f"文件不是有效 UTF-8，已按 gb18030 解码（控制字符占比 {ratio:.2%}）"
    )
    return text, "gb18030", warnings


def _find_rg() -> str | None:
    """契约 4.1b：PATH 优先，其次 CORTEXIA_RG_PATH。"""
    found = shutil.which("rg")
    if found:
        return found
    configured = (os.environ.get("CORTEXIA_RG_PATH") or "").strip()
    if configured and Path(configured).is_file():
        return configured
    return None


def _search_error(code: str, message: str) -> dict:
    return {"ok": False, "error_code": code, "error": message}


def tool_grep_search(args: dict, ctx: WorkspaceToolContext) -> dict:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        return _search_error("BAD_PATTERN", "pattern 不能为空。请提供正则表达式后重试。")

    literal = args.get("literal") is True
    if literal:
        regex = re.compile(re.escape(pattern), 0 if args.get("case_sensitive") is True else re.IGNORECASE)
    else:
        try:
            regex = re.compile(pattern, 0 if args.get("case_sensitive") is True else re.IGNORECASE)
        except re.error as exc:
            return _search_error(
                "BAD_PATTERN",
                f"模式无效：{pattern}。错误：{exc}。请检查语法后重试。",
            )

    start = ctx.workspace.resolve(
        args.get("path") or ".", must_exist=True, must_be_dir=True
    )
    start_relative = ctx.workspace.relative(start)

    max_results = _as_int(args.get("max_results"), 100) or 100
    max_results = max(1, min(max_results, 1000))
    timeout = _as_int(args.get("timeout_seconds"), 30) or 30
    timeout = max(1, min(timeout, 120))
    glob_filter = args.get("glob")
    if not isinstance(glob_filter, str) or not glob_filter.strip():
        glob_filter = None

    ctx.check_permission(
        "grep_search",
        start_relative,
        {"pattern": pattern, "path": start_relative, "glob": glob_filter, "literal": literal},
    )

    rg = _find_rg()
    if rg:
        result = _grep_with_rg(
            rg, pattern, start, start_relative, glob_filter,
            args.get("case_sensitive") is True, max_results, timeout, ctx,
            literal=literal,
        )
        if result is not None:
            return result

    return _grep_with_python(
        regex, start, start_relative, glob_filter, max_results, timeout, ctx
    )


def _grep_with_rg(
    rg: str,
    pattern: str,
    start: Path,
    start_relative: str,
    glob_filter: str | None,
    case_sensitive: bool,
    max_results: int,
    timeout: int,
    ctx: WorkspaceToolContext,
    literal: bool = False,
) -> dict | None:
    argv = [rg, "--json", "--line-number", "--no-heading", "--color", "never"]
    if literal:
        argv.append("--fixed-strings")
    if not case_sensitive:
        argv.append("--ignore-case")
    if glob_filter:
        argv.extend(["--glob", glob_filter])
    for skip in sorted(GREP_SKIP_DIRS):
        argv.extend(["--glob", f"!{skip}/**"])
    argv.extend(["--regexp", pattern, "."])

    try:
        proc = subprocess.run(
            argv,
            cwd=str(start),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if proc.returncode not in (0, 1):
        return None

    matches: list[dict] = []
    search_complete = True
    for line in (proc.stdout or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "match":
            continue
        data = event.get("data") or {}
        path_obj = data.get("path") or {}
        rel = path_obj.get("text") or ""
        line_number = data.get("line_number") or 0
        text = ((data.get("lines") or {}).get("text") or "").rstrip("\n")
        try:
            relative = (start / rel).resolve().relative_to(ctx.workspace.root).as_posix()
        except (ValueError, OSError):
            search_complete = False
            continue
        matches.append(
            {"path": relative, "line": line_number, "text": _clip_line(text)}
        )
        if len(matches) >= max_results:
            break

    warnings = []
    if proc.returncode == 2:
        warnings.append("ripgrep 报告部分文件无法读取，结果可能不完整")
        search_complete = False
    return _grep_result("rg", matches, max_results, search_complete, warnings)


def _grep_with_python(
    regex: re.Pattern,
    start: Path,
    start_relative: str,
    glob_filter: str | None,
    max_results: int,
    timeout: int,
    ctx: WorkspaceToolContext,
) -> dict:
    warnings = ["未找到 ripgrep，已使用 python-fallback，结果可能不完整且较慢。"]
    matches: list[dict] = []
    files_seen = 0
    skipped_dirs = 0
    search_complete = True
    deadline = time.monotonic() + timeout
    root = ctx.workspace.root

    def visit(directory: Path, inherited: list[tuple[str, bool]]) -> bool:
        nonlocal files_seen, skipped_dirs, search_complete
        rules = inherited + _read_gitignore(directory)
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except PermissionError:
            skipped_dirs += 1
            search_complete = False
            return True

        for entry in entries:
            if time.monotonic() > deadline:
                search_complete = False
                return False
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
            except OSError:
                skipped_dirs += 1
                search_complete = False
                continue

            relative = Path(entry.path).relative_to(root).as_posix()
            if is_dir:
                if entry.name in GREP_SKIP_DIRS or _ignored(relative, True, rules):
                    continue
                if not visit(Path(entry.path), rules):
                    return False
                continue
            if not is_file:
                continue
            if _ignored(relative, False, rules):
                continue
            if glob_filter and not fnmatch.fnmatch(entry.name, glob_filter):
                continue

            files_seen += 1
            if files_seen > GREP_MAX_FILES:
                search_complete = False
                return False

            try:
                with open(entry.path, "rb") as handle:
                    raw = handle.read(MAX_READ_BYTES + 1)
            except OSError:
                search_complete = False
                continue
            if len(raw) > MAX_READ_BYTES or b"\x00" in raw[:BINARY_PROBE_BYTES]:
                continue
            text, _, _ = _decode_text(raw, None)
            if text is None:
                continue
            for line_number, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    matches.append(
                        {"path": relative, "line": line_number, "text": _clip_line(line)}
                    )
                    if len(matches) >= max_results:
                        return False
        return True

    try:
        visit(start, [])
    except OSError:
        search_complete = False

    return _grep_result("python-fallback", matches, max_results, search_complete, warnings)


def _grep_result(
    backend: str,
    matches: list[dict],
    max_results: int,
    search_complete: bool,
    warnings: list[str],
) -> dict:
    truncated = len(matches) >= max_results
    result = {
        "ok": True,
        "backend": backend,
        "matches": matches,
        "count": len(matches),
        "truncated": truncated,
        "search_complete": search_complete,
    }
    if truncated:
        result["truncation"] = {
            "shown_lines": len(matches),
            "total_lines": None,
            "shown_tokens": None,
            "total_tokens": None,
            "next_offset": None,
            "reason": f"达到 max_results={max_results}",
        }
    if warnings:
        result["warnings"] = warnings
    return result


def _clip_line(line: str) -> str:
    if len(line) <= LINE_CHAR_LIMIT:
        return line
    return line[:LINE_CHAR_LIMIT] + f"…[本行已截断，原长 {len(line)} 字符]"


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 3)


def _truncate_text(
    text: str, limit_lines: int = OUTPUT_LINE_LIMIT, limit_tokens: int = OUTPUT_TOKEN_LIMIT
) -> tuple[str, dict | None]:
    """契约第 5 节：先按行、再按 token 截断，按字符边界切，返回 (text, truncation)。"""
    lines = text.split("\n")
    total_lines = len(lines)
    total_tokens = _estimate_tokens(text)
    kept = lines[:limit_lines]
    truncated = total_lines > limit_lines
    body = "\n".join(kept)
    if _estimate_tokens(body) > limit_tokens:
        cut = limit_tokens * 3
        body = body[:cut]
        truncated = True
    if not truncated:
        return text, None
    shown_lines = body.count("\n") + 1 if body else 0
    shown_tokens = _estimate_tokens(body)
    note = (
        f"\n... [已截断：显示 {shown_lines}/{total_lines} 行，"
        f"约 {shown_tokens}/{total_tokens} token]"
    )
    return body + note, {
        "shown_lines": shown_lines,
        "total_lines": total_lines,
        "shown_tokens": shown_tokens,
        "total_tokens": total_tokens,
        "next_offset": None,
    }


def _list_error(code: str, message: str) -> dict:
    return {"ok": False, "error_code": code, "error": message}


def _entry_record(path: Path, root: Path) -> dict:
    stat = path.lstat()
    if path.is_symlink():
        kind = "symlink"
    elif path.is_dir():
        kind = "dir"
    else:
        kind = "file"
    return {
        "name": path.name,
        "path": path.relative_to(root).as_posix(),
        "type": kind,
        "size": stat.st_size,
        "mtime": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(stat.st_mtime)),
    }


def tool_list_dir(args: dict, ctx: WorkspaceToolContext) -> dict:
    start = ctx.workspace.resolve(
        args.get("path") or ".", must_exist=True, must_be_dir=True
    )
    start_relative = ctx.workspace.relative(start)
    include_hidden = args.get("include_hidden") is True
    recursive = args.get("recursive") is True
    max_depth = _as_int(args.get("max_depth"), 3) or 3
    max_depth = max(1, min(max_depth, LIST_MAX_DEPTH))
    max_entries = _as_int(args.get("max_entries"), 500) or 500
    max_entries = max(1, min(max_entries, 5000))

    ctx.check_permission(
        "list_dir", start_relative, {"path": start_relative, "recursive": recursive}
    )

    root = ctx.workspace.root
    entries: list[dict] = []
    warnings: list[str] = []
    truncated = False

    def walk(directory: Path, depth: int) -> bool:
        nonlocal truncated
        try:
            children = sorted(
                os.scandir(directory), key=lambda e: (not e.is_dir(follow_symlinks=False), e.name)
            )
        except PermissionError:
            warnings.append(f"跳过无权限目录 {ctx.workspace.relative(directory)}")
            return True
        for child in children:
            if not include_hidden and child.name.startswith("."):
                continue
            child_path = Path(child.path)
            try:
                resolved = child_path.resolve()
            except OSError:
                continue
            if not ctx.workspace.contains(resolved):
                warnings.append(f"跳过工作区外路径 {child.name}")
                continue
            entries.append(_entry_record(child_path, root))
            if len(entries) >= max_entries:
                truncated = True
                return False
            if recursive and depth < max_depth and child.is_dir(follow_symlinks=False):
                if not walk(child_path, depth + 1):
                    return False
        return True

    walk(start, 1)

    result = {
        "ok": True,
        "path": start_relative,
        "entries": entries,
        "count": len(entries),
        "truncated": truncated,
    }
    if truncated:
        result["truncation"] = {
            "shown_lines": len(entries),
            "total_lines": None,
            "shown_tokens": None,
            "total_tokens": None,
            "next_offset": None,
            "reason": f"达到 max_entries={max_entries}",
        }
    if warnings:
        result["warnings"] = warnings
    return result


def tool_glob_files(args: dict, ctx: WorkspaceToolContext) -> dict:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern.strip():
        return _list_error("BAD_PATTERN", "pattern 不能为空。请提供 glob 模式后重试。")
    pattern = pattern.strip()

    start = ctx.workspace.resolve(
        args.get("path") or ".", must_exist=True, must_be_dir=True
    )
    start_relative = ctx.workspace.relative(start)
    max_results = _as_int(args.get("max_results"), 500) or 500
    max_results = max(1, min(max_results, 5000))
    include_dirs = args.get("include_dirs") is True

    ctx.check_permission(
        "glob_files", start_relative, {"pattern": pattern, "path": start_relative}
    )

    root = ctx.workspace.root
    files: list[str] = []
    warnings: list[str] = []
    truncated = False
    try:
        iterator = start.glob(pattern)
        for path in iterator:
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if not ctx.workspace.contains(resolved):
                warnings.append(f"跳过工作区外路径 {path.name}")
                continue
            if resolved.is_dir() and not include_dirs:
                continue
            files.append(resolved.relative_to(root).as_posix())
            if len(files) >= max_results:
                truncated = True
                break
    except (ValueError, NotImplementedError, OSError) as exc:
        return _list_error(
            "BAD_PATTERN",
            f"模式无效：{pattern}。错误：{exc}。请检查语法后重试。",
        )

    files.sort()
    result = {
        "ok": True,
        "pattern": pattern,
        "files": files,
        "count": len(files),
        "truncated": truncated,
    }
    if truncated:
        result["truncation"] = {
            "shown_lines": len(files),
            "total_lines": None,
            "shown_tokens": None,
            "total_tokens": None,
            "next_offset": None,
            "reason": f"达到 max_results={max_results}",
        }
    if warnings:
        result["warnings"] = warnings
    return result


def _line_of_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _count_lines(text: str) -> int:
    if not text:
        return 0
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return len(lines)


def _simple_diff(path: str, before: str, after: str, status: str) -> dict:
    return {
        "file": path,
        "status": status,
        "additions": _count_lines(after),
        "deletions": _count_lines(before),
        "patch": "",
    }


def _legacy_patch(args: dict, ctx: WorkspaceToolContext) -> dict:
    old_text = args.get("old_text")
    new_text = args.get("new_text")
    if not isinstance(old_text, str) or not old_text:
        return _list_error("BAD_PATTERN", "old_text 不能为空。请提供要被替换的原文片段。")
    if not isinstance(new_text, str):
        return _list_error("BAD_PATTERN", "new_text 必须是字符串（删除内容请传空串）。")

    target = ctx.workspace.resolve(args.get("path"), must_exist=True)
    relative = ctx.workspace.relative(target)
    try:
        original = target.read_bytes().decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return _list_error(
            "ENCODING",
            f"无法用 utf-8 解码 {relative}。apply_patch 只支持 UTF-8 文本文件。",
        )
    except OSError as exc:
        return _list_error("INTERNAL", f"读取失败: {exc}")

    # 统一按 LF 匹配，写回时还原原始换行风格，避免 CRLF 文件匹配失败或被改写。
    newline = "\r\n" if "\r\n" in original else "\n"
    working = original.replace("\r\n", "\n") if newline == "\r\n" else original
    needle = old_text.replace("\r\n", "\n") if newline == "\r\n" else old_text
    replacement = new_text.replace("\r\n", "\n") if newline == "\r\n" else new_text

    replace_all = args.get("replace_all") is True
    count = working.count(needle)
    if count == 0:
        return _list_error(
            "NOT_FOUND",
            f"在 {relative} 中没有找到 old_text。请先用 read_file 确认原文后再试。",
        )
    if count > 1 and not replace_all:
        return _list_error(
            "AMBIGUOUS",
            f"old_text 在 {relative} 中匹配到 {count} 处。请提供更长的上下文，"
            "或设置 replace_all=true。",
        )

    patched = working.replace(needle, replacement) if replace_all else working.replace(
        needle, replacement, 1
    )
    if newline == "\r\n":
        patched = patched.replace("\n", "\r\n")
    encoded = patched.encode("utf-8")
    if len(encoded) > MAX_WRITE_BYTES:
        return _list_error(
            "TOO_LARGE",
            f"写入内容过大（{len(encoded)} 字节），上限 {MAX_WRITE_BYTES} 字节。",
        )

    ctx.check_permission(
        "apply_patch",
        relative,
        {
            "path": relative,
            "replacements": count if replace_all else 1,
            "old_preview": old_text[:200],
            "new_preview": new_text[:200],
        },
    )

    old_n = len(needle.splitlines())
    new_n = len(replacement.splitlines())
    regions: list[dict] = []
    search_from = 0
    for _ in range(count if replace_all else 1):
        index = working.find(needle, search_from)
        if index < 0:
            break
        start_line = _line_of_offset(working, index)
        regions.append(
            {
                "line_start": start_line,
                "line_end": start_line + max(old_n - 1, 0),
                "lines_added": max(new_n - old_n, 0),
                "lines_removed": max(old_n - new_n, 0),
                "lines_changed": min(old_n, new_n),
            }
        )
        search_from = index + len(needle)

    regions_truncated = len(regions) > 100
    shown_regions = regions[:100]
    changes = {
        "line_start": shown_regions[0]["line_start"],
        "line_end": shown_regions[-1]["line_end"],
        "lines_added": sum(r["lines_added"] for r in regions),
        "lines_removed": sum(r["lines_removed"] for r in regions),
        "lines_changed": sum(r["lines_changed"] for r in regions),
        "regions": shown_regions,
    }
    if regions_truncated:
        changes["regions_truncated"] = True

    try:
        with ctx.lock("workspace:write", mode="exclusive", timeout_s=_lock_timeout(ctx)):
            target.write_bytes(encoded)
    except OSError as exc:
        return _list_error("INTERNAL", f"写入失败: {exc}")

    evidence = _readback_evidence(
        target, relative, encoded, op="update", replacements=len(regions),
        changes={k: changes[k] for k in ("line_start", "line_end", "lines_added",
                                         "lines_removed", "lines_changed")})
    if not evidence["ok"]:
        result = {
            "ok": False,
            "error": "补丁写入后回读校验失败",
            "error_code": "VERIFY_FAILED",
            "path": relative,
            "replacements": len(regions),
            "bytes": len(encoded),
            "changes": changes,
        }
        result[tool_runtime.META_KEY] = tool_runtime.make_meta(
            status="partial", summary=f"更新 {relative} 后回读内容不一致",
            evidence=[evidence],
            error=_meta_error("VERIFY_FAILED", result["error"]))
        return result
    result = {
        "ok": True,
        "path": relative,
        "replacements": len(regions),
        "bytes": len(encoded),
        "changes": changes,
    }
    if regions_truncated:
        result["warnings"] = ["改动区域超过 100 处，regions 只保留前 100 条"]
    result[tool_runtime.META_KEY] = tool_runtime.make_meta(
        status="success", summary=f"已更新 {relative}（{len(regions)} 处）",
        evidence=[evidence], warnings=result.get("warnings"))
    return result


def tool_apply_patch(args: dict, ctx: WorkspaceToolContext) -> dict:
    if args.get("patchText") is None and ("old_text" in args or "new_text" in args):
        return _legacy_patch(args, ctx)
    patch_text = args.get("patchText")
    if not isinstance(patch_text, str) or not patch_text.strip():
        return _list_error("BAD_PATTERN", "patchText 不能为空。请提供完整的补丁文本。")
    if len(patch_text.encode("utf-8")) > PATCH_MAX_BYTES:
        return _list_error("TOO_LARGE", f"补丁过大，上限 {PATCH_MAX_BYTES} 字节。")

    try:
        hunks = parse_patch(patch_text)
    except PatchError as exc:
        return _list_error("BAD_PATCH", f"patch verification failed: {exc}")
    if not hunks:
        return _list_error("BAD_PATCH", "patch rejected: empty patch")
    if len(hunks) > PATCH_MAX_HUNKS:
        return _list_error("TOO_LARGE", f"补丁包含 {len(hunks)} 个文件操作，上限 {PATCH_MAX_HUNKS}。")

    # 第一阶段：全部校验通过前不写盘
    prepared: list[dict] = []
    updates: dict[Path, str | None] = {}
    for hunk in hunks:
        target = ctx.workspace.resolve(hunk.path, for_write=True)
        relative = ctx.workspace.relative(target)

        if hunk.type == "add":
            content = hunk.contents if (hunk.contents.endswith("\n") or hunk.contents == "") else hunk.contents + "\n"
            prepared.append(
                {
                    "hunk": hunk,
                    "target": target,
                    "relative": relative,
                    "content": content,
                    "before": "",
                    "after": content.lstrip("\ufeff"),
                    "move_target": None,
                }
            )
            updates[target] = content
            continue

        if hunk.type == "delete":
            if target in updates and updates[target] is None:
                return _list_error(
                    "BAD_PATCH",
                    f"patch verification failed: Failed to delete {relative}: file does not exist",
                )
            if target in updates:
                before = (updates[target] or "").lstrip("\ufeff")
            else:
                if not target.is_file():
                    return _list_error(
                        "BAD_PATCH",
                        f"patch verification failed: Failed to delete {relative}: file does not exist",
                    )
                before = _read_patch_text(target, relative)
                if before is None:
                    return _list_error("ENCODING", f"无法用 utf-8 解码 {relative}。apply_patch 只支持 UTF-8 文本文件。")
            prepared.append(
                {
                    "hunk": hunk,
                    "target": target,
                    "relative": relative,
                    "content": None,
                    "before": before,
                    "after": "",
                    "move_target": None,
                }
            )
            updates[target] = None
            continue

        if target in updates and updates[target] is None:
            return _list_error(
                "BAD_PATCH",
                f"patch verification failed: Failed to read file to update {relative}: file does not exist",
            )
        if target in updates:
            original = updates[target] or ""
        else:
            if target.exists() and target.is_dir():
                return _list_error(
                    "BAD_PATCH",
                    f"patch verification failed: Failed to read file to update {relative}: path is a directory",
                )
            if not target.is_file():
                return _list_error(
                    "BAD_PATCH",
                    f"patch verification failed: Failed to read file to update {relative}: file does not exist",
                )
            original = _read_patch_text(target, relative)
            if original is None:
                return _list_error("ENCODING", f"无法用 utf-8 解码 {relative}。apply_patch 只支持 UTF-8 文本文件。")
        try:
            content, bom = derive_patch(relative, hunk.chunks or [], original)
        except PatchError as exc:
            return _list_error("BAD_PATCH", f"patch verification failed: {exc}")
        next_text = ("\ufeff" if bom else "") + content
        move_target = None
        if hunk.move_path:
            move_target = ctx.workspace.resolve(hunk.move_path, for_write=True)
            if move_target == target:
                move_target = None
        prepared.append(
            {
                "hunk": hunk,
                "target": target,
                "relative": relative,
                "content": next_text,
                "before": original.lstrip("\ufeff"),
                "after": content.lstrip("\ufeff"),
                "move_target": move_target,
            }
        )
        if move_target is not None:
            updates[target] = None
            updates[move_target] = next_text
        else:
            updates[target] = next_text

    for change in prepared:
        if change["content"] is not None and len(change["content"].encode("utf-8")) > MAX_WRITE_BYTES:
            return _list_error(
                "TOO_LARGE",
                f"{change['relative']} 写入内容过大，上限 {MAX_WRITE_BYTES} 字节。",
            )

    files = []
    for change in prepared:
        hunk = change["hunk"]
        if hunk.type == "add":
            files.append(_simple_diff(change["relative"], "", change["after"], "added"))
        elif hunk.type == "delete":
            files.append(_simple_diff(change["relative"], change["before"], "", "deleted"))
        else:
            name = ctx.workspace.relative(change["move_target"]) if change["move_target"] else change["relative"]
            files.append(_simple_diff(name, change["before"], change["after"], "modified"))

    resources = []
    for change in prepared:
        resources.append(change["relative"])
        if change["move_target"] is not None:
            resources.append(ctx.workspace.relative(change["move_target"]))
    resources = list(dict.fromkeys(resources))

    ctx.check_permission(
        "apply_patch",
        ", ".join(resources),
        {
            "files": [f["file"] for f in files],
            "additions": sum(f["additions"] for f in files),
            "deletions": sum(f["deletions"] for f in files),
        },
    )

    # 第二阶段：顺序落盘
    completed: list[str] = []
    try:
        lock_cm = ctx.lock("workspace:write", mode="exclusive", timeout_s=_lock_timeout(ctx))
    except Exception:
        raise
    with lock_cm:
        for change in prepared:
            hunk = change["hunk"]
            target: Path = change["target"]
            try:
                if hunk.type == "delete":
                    target.unlink()
                else:
                    move_target = change["move_target"]
                    write_target = move_target or target
                    write_target.parent.mkdir(parents=True, exist_ok=True)
                    write_target.write_bytes(change["content"].encode("utf-8"))
                    if move_target is not None:
                        target.unlink()
            except OSError as exc:
                done = f"。已完成: {', '.join(completed)}" if completed else ""
                return _list_error("INTERNAL", f"应用补丁失败: {exc}{done}")
            completed.append(ctx.workspace.relative(change["move_target"] or target))

    # 同一文件可能被多个 hunk 连续修改：按最终落盘状态校验（同一路径只留最后一次期望）
    final_expected: dict[str, bytes | None] = {}
    final_op: dict[str, str] = {}
    for change in prepared:
        hunk = change["hunk"]
        target: Path = change["target"]
        if hunk.type == "delete":
            rel = change["relative"]
            final_expected[rel] = None
            final_op[rel] = "delete"
            continue
        if change["move_target"] is not None:
            final_expected[change["relative"]] = None
            final_op[change["relative"]] = "move_from"
        write_target = change["move_target"] or target
        rel = ctx.workspace.relative(write_target)
        final_expected[rel] = change["content"].encode("utf-8")
        final_op[rel] = "move_to" if change["move_target"] is not None else hunk.type

    file_changes: dict[str, dict] = {}
    for f in files:
        item = file_changes.setdefault(f["file"], {"additions": 0, "deletions": 0,
                                                   "ops": [], "status": f["status"]})
        item["additions"] += f.get("additions", 0)
        item["deletions"] += f.get("deletions", 0)
        item["status"] = f["status"]
    evidence: list[dict] = []
    for rel, expected in final_expected.items():
        op = final_op.get(rel, "update")
        if expected is None:
            target = ctx.workspace.root / rel
            info = {"kind": "readback", "ok": not target.exists(), "path": rel,
                    "op": op, "bytes": 0, "lines": 0, "sha256": ""}
            if target.exists():
                info["error"] = "期望文件已删除/移走但仍存在"
            if rel in file_changes:
                info["changes"] = file_changes[rel]
            evidence.append(info)
            continue
        target = ctx.workspace.root / rel
        item = _readback_evidence(target, rel, expected, op=op,
                                  changes=file_changes.get(rel))
        evidence.append(item)

    summary = "Success. Updated the following files:\n" + "\n".join(
        f"{'A' if f['status'] == 'added' else 'D' if f['status'] == 'deleted' else 'M'} {f['file']}"
        for f in files
    )
    failed = [e for e in evidence if not e.get("ok")]
    if failed:
        out = {
            "ok": False,
            "error": "补丁写入后回读校验失败: " + ", ".join(e["path"] for e in failed),
            "error_code": "VERIFY_FAILED",
            "summary": summary,
            "files": files,
            "additions": sum(f["additions"] for f in files),
            "deletions": sum(f["deletions"] for f in files),
        }
        out[tool_runtime.META_KEY] = tool_runtime.make_meta(
            status="partial", summary=f"补丁已应用但 {len(failed)} 个文件回读不一致",
            evidence=evidence, error=_meta_error("VERIFY_FAILED", out["error"]))
        return out
    out = {
        "ok": True,
        "summary": summary,
        "files": files,
        "additions": sum(f["additions"] for f in files),
        "deletions": sum(f["deletions"] for f in files),
    }
    out[tool_runtime.META_KEY] = tool_runtime.make_meta(
        status="success", summary=summary.split("\n", 1)[0],
        evidence=evidence)
    return out


def _read_patch_text(target: Path, relative: str) -> str | None:
    try:
        return target.read_bytes().decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    except OSError as exc:
        raise PatchError(f"Failed to read {relative}: {exc}")


def _read_gitignore(directory: Path) -> list[tuple[str, bool]]:
    """读取单层 .gitignore，返回 [(pattern, negated)]。"""
    path = directory / ".gitignore"
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rules: list[tuple[str, bool]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated:
            line = line[1:].strip()
        if not line:
            continue
        if line.startswith("/"):
            line = line[1:]
        rules.append((line, negated))
    return rules


def _ignored(relative: str, is_dir: bool, rules: list[tuple[str, bool]]) -> bool:
    ignored = False
    name = relative.rsplit("/", 1)[-1]
    for pattern, negated in rules:
        dir_only = pattern.endswith("/")
        target = pattern.rstrip("/")
        if dir_only and not is_dir:
            continue
        if "/" in target:
            hit = fnmatch.fnmatch(relative, target) or fnmatch.fnmatch(relative, target + "/**")
        else:
            hit = fnmatch.fnmatch(name, target)
        if hit:
            ignored = not negated
    return ignored


def _lock_timeout(ctx: "WorkspaceToolContext", default: float = 5.0) -> float:
    """资源锁等待时间：不超过本次 run 剩余时间（没有活动 run 时用默认值）。"""
    try:
        rem = ctx.remaining_ms()
    except Exception:
        rem = None
    if rem is None:
        return float(default)
    return max(0.05, min(float(default), rem / 1000.0))


def _meta_error(code: str, message: str) -> dict:
    info = tool_runtime.error_info(code)
    return {"category": info["category"], "retryable": info["retryable"],
            "reason": str(message or "")[:500]}


def _readback_evidence(target: Path, relative: str, expected: bytes | None = None,
                       *, op: str = "write", **extra) -> dict:
    """写后回读证据：hash、字节数、行数；expected 给出时比对内容是否一致。"""
    item = {"kind": "readback", "ok": False, "path": relative, "op": op,
            "bytes": 0, "lines": 0, "sha256": ""}
    item.update(extra)
    try:
        raw = target.read_bytes()
    except OSError as exc:
        item["error"] = str(exc)
        return item
    item["bytes"] = len(raw)
    item["lines"] = len(raw.decode("utf-8", errors="replace").splitlines())
    item["sha256"] = hashlib.sha256(raw).hexdigest()
    item["ok"] = expected is None or raw == expected
    return item


def tool_write_file(args: dict, ctx: WorkspaceToolContext) -> dict:
    path = args.get("path")
    content = args.get("content")
    if not isinstance(content, str):
        return {"error": "content 必须是字符串"}

    encoded = content.encode("utf-8")
    if len(encoded) > MAX_WRITE_BYTES:
        return {"error": f"写入内容过大，上限 {MAX_WRITE_BYTES} 字节"}

    target = ctx.workspace.resolve(path, for_write=True)
    relative = ctx.workspace.relative(target)
    exists = target.exists()
    overwrite = args.get("overwrite") is True

    if exists and not overwrite:
        return {
            "error": f"文件已存在：{relative}。如需覆盖，请设置 overwrite=true"
        }

    ctx.check_permission(
        "write_file",
        relative,
        {
            "path": relative,
            "bytes": len(encoded),
            "overwrite": exists,
            "preview": content[:500],
        },
    )

    try:
        with ctx.lock("workspace:write", mode="exclusive", timeout_s=_lock_timeout(ctx)):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    except Exception as exc:
        return {"error": f"写入失败: {exc}"}

    expected_written = content.replace("\n", os.linesep).encode("utf-8")
    evidence = _readback_evidence(
        target, relative, expected_written, op="create" if not exists else "overwrite",
        content_lines=len(content.splitlines()))
    evidence["expected_bytes"] = len(encoded)
    if not evidence["ok"]:
        out = {"ok": False, "error": "写入后回读校验失败", "error_code": "VERIFY_FAILED",
               "path": relative, "bytes": len(encoded)}
        out[tool_runtime.META_KEY] = tool_runtime.make_meta(
            status="partial", summary=f"写入 {relative} 后回读内容不一致",
            evidence=[evidence],
            error=_meta_error("VERIFY_FAILED", out["error"]))
        return out
    out = {"success": True, "path": relative, "bytes": len(encoded)}
    out[tool_runtime.META_KEY] = tool_runtime.make_meta(
        status="success", summary=f"已写入 {relative}（{len(encoded)} 字节）",
        evidence=[evidence])
    return out


def _find_bash() -> str | None:
    configured = (os.environ.get("CORTEXIA_BASH_PATH") or "").strip()
    if configured and Path(configured).is_file():
        return configured
    for candidate in BASH_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return shutil.which("bash")


def _to_posix(path: Path) -> str:
    """D:\\a\\b -> /d/a/b（仅用于 bash 的 cd 参数）。"""
    text = str(path)
    if len(text) >= 2 and text[1] == ":":
        drive = text[0].lower()
        rest = text[2:].replace("\\", "/")
        return f"/{drive}{rest}"
    return text.replace("\\", "/")


def _normalize_pwd(pwd_w: str) -> str | None:
    """pwd -W 输出归一为 Windows 绝对路径；不是绝对路径时返回 None。"""
    text = pwd_w.strip()
    if not text:
        return None
    normalized = os.path.normpath(text)
    if not os.path.isabs(normalized):
        return None
    return normalized


def _kill_tree(pid: int) -> bool:
    """终止进程树；返回是否成功发起并完成终止（Windows 看 taskkill 退出码）。"""
    if os.name == "nt" and Path(TASKKILL_EXE).is_file():
        try:
            proc = subprocess.run(
                [TASKKILL_EXE, "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return proc.returncode == 0
        except OSError:
            return False
    try:
        os.kill(pid, 9)
        return True
    except OSError:
        return False


def _command_writes(command: str) -> bool:
    """带写动作的命令返回 True（拿 workspace:write 锁）。保守策略：不能确定只读就算写。"""
    text = (command or "").strip()
    if _MUTATING_COMMAND_RE.search(text) or _REDIRECT_RE.search(text):
        return True
    return _READONLY_SAFE_COMMANDS.match(text) is None and re.match(
        r"^\s*(pwd|cd|chdir|exit|true|false|which|whoami|date|uname|hostname)\b",
        text, re.IGNORECASE) is None


def tool_execute_command(args: dict, ctx: WorkspaceToolContext) -> dict:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        return {"error": "command 不能为空"}

    warnings: list[str] = []
    if args.get("cwd"):
        cwd = ctx.workspace.resolve(args["cwd"], must_exist=True, must_be_dir=True)
    else:
        cwd = ctx.cwd
    cwd_relative = ctx.workspace.relative(cwd)

    timeout = _as_int(args.get("timeout_seconds"), DEFAULT_TIMEOUT_SECONDS)
    timeout = max(1, min(timeout or DEFAULT_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS))

    risk, reason = command_risk(command, ctx.workspace, cwd)
    if risk == "deny":
        raise PermissionDenied(f"危险命令已拦截：{reason}")

    ctx.check_permission(
        "execute_command",
        command,
        {
            "command": command,
            "cwd": cwd_relative,
            "timeout_seconds": timeout,
            "risk": risk,
            "risk_reason": reason,
        },
        risk=risk,
    )

    bash = _find_bash()
    if bash is None:
        return {
            "error": "未找到 bash。请安装 Git for Windows 或设置 CORTEXIA_BASH_PATH。",
            "error_code": "SHELL_MISSING",
            "ok": False,
        }

    env = {k: v for k, v in os.environ.items() if k != "PWD"}
    env.update(
        {
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "CORTEXIA_WORKSPACE": str(ctx.workspace.root),
        }
    )

    script = (
        f'cd -- "{_to_posix(cwd)}" && {{ {command} ; }} ; __rc=$? ; '
        f'printf "\n{PWD_MARKER}%s\n" "$(pwd -W)" ; exit $__rc'
    )

    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

    write_cmd = _command_writes(command)
    try:
        lock_cm = (ctx.lock("workspace:write", mode="exclusive", timeout_s=_lock_timeout(ctx))
                   if write_cmd else contextlib.nullcontext())
        lock_cm.__enter__()
    except tool_runtime.ResourceBusy as exc:
        return {
            "error": str(exc), "ok": False, "error_code": "BUSY",
            "resource": getattr(exc, "resource", "workspace:write"),
            "holder_run_id": getattr(exc, "holder_run_id", ""),
            "holder_tool": getattr(exc, "holder_tool", ""),
        }
    try:
        proc = subprocess.Popen(
            [bash, "-c", script],
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            shell=False,
            creationflags=creationflags,
        )
        started_cmd = time.monotonic()
        timed_out = False
        aborted_exc: Exception | None = None
        stdout = stderr = ""
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                elapsed = time.monotonic() - started_cmd
                limit = float(timeout)
                rem = ctx.remaining_ms()
                if rem is not None:
                    limit = min(limit, max(0.0, rem / 1000.0))
                if elapsed >= limit:
                    timed_out = True
                    break
                try:
                    ctx.check_abort()
                except Exception as exc:  # noqa: BLE001 - 控制异常统一按中止处理
                    aborted_exc = exc
                    break
        duration_ms = int((time.monotonic() - started_cmd) * 1000)

        if timed_out or aborted_exc is not None:
            killed_tree = False
            if os.name == "nt":
                killed_tree = _kill_tree(proc.pid)
            else:
                proc.kill()
                killed_tree = True
            # 子进程树可能还有进程占着管道：只等主进程被回收，不阻塞等管道读完
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except Exception:
                    pass
            stdout, stderr = "", ""
            evidence = [{
                "kind": "process", "ok": False, "exit_code": proc.returncode,
                "duration_ms": duration_ms, "killed": True,
                "killed_tree": killed_tree, "timeout_seconds": timeout,
                "command": command[:500], "cwd": cwd_relative,
            }]
            if aborted_exc is not None:
                warnings.append("命令被中止，已终止进程树")
                msg = str(aborted_exc) or "操作已取消"
                out = {
                    "error": msg,
                    "aborted": True,
                    "error_code": "ABORTED",
                    "ok": False,
                    "stdout": stdout[-MAX_OUTPUT_CHARS:],
                    "stderr": stderr[-MAX_ERROR_CHARS:],
                    "cwd": cwd_relative,
                    "warnings": warnings,
                }
                out[tool_runtime.META_KEY] = tool_runtime.make_meta(
                    status="aborted", summary="命令已中止", evidence=evidence,
                    warnings=warnings, error=_meta_error("ABORTED", msg))
                return out
            warnings.append(f"命令执行超过 {timeout} 秒，已终止进程树")
            out = {
                "error": f"命令执行超过 {timeout} 秒，已终止",
                "error_code": "TIMEOUT",
                "ok": False,
                "stdout": stdout[-MAX_OUTPUT_CHARS:],
                "stderr": stderr[-MAX_ERROR_CHARS:],
                "cwd": cwd_relative,
                "warnings": warnings,
            }
            out[tool_runtime.META_KEY] = tool_runtime.make_meta(
                status="timeout", summary=f"命令超时（{timeout}s）已终止进程树",
                evidence=evidence, warnings=warnings,
                error=_meta_error("TIMEOUT", out["error"]))
            return out
    finally:
        lock_cm.__exit__(None, None, None)

    stdout = stdout or ""
    stderr = stderr or ""
    marker_index = stdout.rfind(PWD_MARKER)
    if marker_index >= 0:
        tail = stdout[marker_index + len(PWD_MARKER):]
        pwd_raw = tail.splitlines()[0].strip() if tail.strip() else ""
        stdout = stdout[:marker_index].rstrip("\n")
        normalized = _normalize_pwd(pwd_raw)
        if normalized is None:
            return {
                "error": f"命令结束目录无法归一为绝对路径（pwd -W 输出 {pwd_raw!r}）。",
                "error_code": "INTERNAL",
                "ok": False,
                "stdout": stdout[-MAX_OUTPUT_CHARS:],
                "stderr": stderr[-MAX_ERROR_CHARS:],
                "cwd": cwd_relative,
            }
        if ctx.workspace.contains(normalized):
            ctx.cwd = Path(normalized)
        else:
            warnings.append(
                f"命令结束目录 {normalized} 不在工作区内，cwd 未切换，仍为 {cwd_relative}"
            )
    else:
        warnings.append(f"未能获取命令结束目录，cwd 保持为 {cwd_relative}")

    evidence = [{
        "kind": "process", "ok": proc.returncode == 0,
        "exit_code": proc.returncode, "duration_ms": duration_ms,
        "killed": False, "killed_tree": False, "timeout_seconds": timeout,
        "command": command[:500], "cwd": cwd_relative,
    }]
    result = {
        "stdout": stdout[-MAX_OUTPUT_CHARS:],
        "stderr": stderr[-MAX_ERROR_CHARS:],
        "exit_code": proc.returncode,
        "cwd": cwd_relative,
    }
    if warnings:
        result["warnings"] = warnings
    result[tool_runtime.META_KEY] = tool_runtime.make_meta(
        status="success",
        summary=f"命令退出码 {proc.returncode}（{duration_ms}ms）",
        evidence=evidence, warnings=warnings)
    return result


WORKSPACE_TOOL_FUNCTIONS.update(
    {
        "read_file": tool_read_file,
        "write_file": tool_write_file,
        "execute_command": tool_execute_command,
        "grep_search": tool_grep_search,
        "list_dir": tool_list_dir,
        "glob_files": tool_glob_files,
        "apply_patch": tool_apply_patch,
    }
)


# ---------------------------------------------------------------------------
# 工具 Schema 导出（供模型原生 Function Calling）
# ---------------------------------------------------------------------------


def tool_schemas(allowed_tools: tuple[str, ...] | None = None) -> list[dict]:
    """把工具定义转成 Function Calling 用的 JSON Schema 列表。"""
    allowed = set(allowed_tools) if allowed_tools is not None else None
    return [
        {
            "name": tool["name"],
            "description": tool["description"],
            "input_schema": tool["input_schema"],
        }
        for tool in WORKSPACE_TOOLS
        if allowed is None or tool["name"] in allowed
    ]
