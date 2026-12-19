#!/usr/bin/env python3
"""cortexia_skill_check — 技能静态校验

技能是给模型的说明书，写错了模型会照着错的做。这里做能机器判断的检查，
把"技能是否还和代码对得上"变成一条命令。

检查项：
    frontmatter    name 是 kebab-case、description 非空且不超长
    body-length    正文不超过 MAX_BODY_LINES 行
    cli-command    正文引用的 cortexia-ai.py <子命令> 真实存在
    tool-name      正文引用的工作区工具名真实存在
    enables        声明的额外工具真实存在
    stale          超过 STALE_DAYS 天没校验（正文里的「最后校验: YYYY-MM-DD」）

用法：
    python cortexia-ai.py skill check
    python cortexia-ai.py skill check --strict   # stale 也算失败
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from cortexia_frontmatter import parse_frontmatter
from cortexia_skills import SKILL_ROOTS, _NAME_RE

MAX_BODY_LINES = 80
MAX_DESCRIPTION_CHARS = 300
STALE_DAYS = 90
CHECKED_RE = re.compile(r"最后校验[:：]\s*(\d{4}-\d{2}-\d{2})")
CLI_RE = re.compile(r"cortexia-ai\.py\s+([a-z][a-z0-9-]+)")
# 正文里出现这些词时，才去核对是不是工作区工具名
TOOL_CANDIDATE_RE = re.compile(r"`([a-z][a-z0-9_]{2,})`")

SEVERITY_ERROR = "error"
SEVERITY_WARN = "warn"


@dataclass(frozen=True)
class Issue:
    skill: str
    check: str
    severity: str
    message: str


def _cli_commands(code_dir: Path | None = None) -> set[str]:
    """从 cortexia-ai.py 的 argparse 定义里抓子命令名。"""
    cli_path = (Path(code_dir) if code_dir else Path(__file__).resolve().parent) / "cortexia-ai.py"
    try:
        text = cli_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()
    return set(re.findall(r'add_parser\(\s*"([a-z][a-z0-9-]+)"', text))


def _workspace_tools() -> set[str]:
    try:
        from cortexia_workspace_tools import WORKSPACE_TOOLS
    except Exception:
        return set()
    return {str(tool.get("name") or "") for tool in WORKSPACE_TOOLS if tool.get("name")}


def _plugin_tools() -> set[str]:
    try:
        from cortexia_plugins import plugin_tools
    except Exception:
        return set()
    try:
        return set(plugin_tools().keys())
    except Exception:
        return set()


def _skill_files(skill_roots=None) -> list[Path]:
    """扫描所有技能根目录下的 SKILL.md。

    这里不复用 discover_skills()：它会把 frontmatter 不合法的技能直接丢掉，
    而校验器的职责恰恰是把这些坏技能报出来。
    """
    files: list[Path] = []
    seen: set[str] = set()
    for root in (skill_roots if skill_roots is not None else SKILL_ROOTS):
        if not root.is_dir():
            continue
        for entry in sorted(root.iterdir()):
            skill_file = entry / "SKILL.md" if entry.is_dir() else entry
            if not skill_file.is_file() or skill_file.suffix.lower() != ".md":
                continue
            if skill_file in seen:
                continue
            seen.add(skill_file)
            files.append(skill_file)
    return files


def _looks_like_bad_tool(candidate: str, tool_names: set[str]) -> bool:
    """判断一个反引号里的词是不是拼错/写错的工作区工具名。

    只报两类：与真实工具名编辑距离为 1 的（read_fil → read_file），
    以及截断掉一两个字符的（write_fle → write_file）。
    短词（≤4 字符）不参与前缀判断，避免把 glob 这类参数名误报成 glob_files。
    """
    if candidate in tool_names:
        return False
    for tool in tool_names:
        if len(candidate) >= 5 and tool.startswith(candidate) and len(tool) - len(candidate) <= 2:
            return True
        if abs(len(tool) - len(candidate)) <= 1 and _edit_distance(candidate, tool) <= 1:
            return True
    return False


def _edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def check_skill(path: Path, cli_commands: set[str], tool_names: set[str],
                today: date | None = None) -> list[Issue]:
    today = today or date.today()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [Issue(path.parent.name, "read", SEVERITY_ERROR, f"读取失败: {exc}")]

    meta, body = parse_frontmatter(text)
    name = str(meta.get("name") or "").strip()
    label = name or path.parent.name
    issues: list[Issue] = []

    if not name:
        issues.append(Issue(label, "frontmatter", SEVERITY_ERROR, "缺少 name"))
    elif not _NAME_RE.match(name):
        issues.append(Issue(label, "frontmatter", SEVERITY_ERROR, f"name 不是 kebab-case: {name}"))

    description = str(meta.get("description") or "").strip()
    if not description:
        issues.append(Issue(label, "frontmatter", SEVERITY_ERROR, "缺少 description"))
    elif len(description) > MAX_DESCRIPTION_CHARS:
        issues.append(Issue(
            label, "frontmatter", SEVERITY_ERROR,
            f"description {len(description)} 字符，超过 {MAX_DESCRIPTION_CHARS}",
        ))

    body_lines = [line for line in body.splitlines() if line.strip()]
    if len(body_lines) > MAX_BODY_LINES:
        issues.append(Issue(
            label, "body-length", SEVERITY_WARN,
            f"正文 {len(body_lines)} 行，超过 {MAX_BODY_LINES} 行，考虑拆分或精简",
        ))

    if cli_commands:
        for command in sorted(set(CLI_RE.findall(text))):
            if command not in cli_commands:
                issues.append(Issue(
                    label, "cli-command", SEVERITY_ERROR,
                    f"引用了不存在的子命令: cortexia-ai.py {command}",
                ))

    if tool_names:
        for candidate in sorted(set(TOOL_CANDIDATE_RE.findall(text))):
            if _looks_like_bad_tool(candidate, tool_names):
                issues.append(Issue(
                    label, "tool-name", SEVERITY_ERROR,
                    f"疑似写错的工作区工具名: {candidate}",
                ))

    enables_raw = meta.get("enables") or []
    if isinstance(enables_raw, str):
        enables_raw = [item.strip() for item in enables_raw.split(",") if item.strip()]
    if tool_names:
        for tool in enables_raw:
            tool = str(tool).strip()
            if tool and tool not in tool_names:
                issues.append(Issue(
                    label, "enables", SEVERITY_ERROR,
                    f"enables 声明了不存在的工具: {tool}",
                ))

    match = CHECKED_RE.search(text)
    if not match:
        issues.append(Issue(
            label, "stale", SEVERITY_WARN,
            "正文没有「最后校验: YYYY-MM-DD」标记，无法判断是否过期",
        ))
    else:
        try:
            checked = datetime.strptime(match.group(1), "%Y-%m-%d").date()
        except ValueError:
            checked = None
        if checked is None:
            issues.append(Issue(
                label, "stale", SEVERITY_WARN, f"最后校验日期无法解析: {match.group(1)}",
            ))
        elif (today - checked).days > STALE_DAYS:
            issues.append(Issue(
                label, "stale", SEVERITY_WARN,
                f"最后校验于 {checked}，已超过 {STALE_DAYS} 天",
            ))

    return issues


def check_all(today: date | None = None, code_dir: Path | None = None,
              skill_roots=None) -> tuple[list[Path], list[Issue]]:
    cli_commands = _cli_commands(code_dir)
    tool_names = _workspace_tools() | _plugin_tools()
    files = _skill_files(skill_roots)
    issues: list[Issue] = []
    for path in files:
        issues.extend(check_skill(path, cli_commands, tool_names, today=today))
    return files, issues


def format_report(files: list[Path], issues: list[Issue]) -> str:
    if not files:
        return "没有找到任何技能（skills/ 和 .claude/skills/ 都是空的）"

    errors = [item for item in issues if item.severity == SEVERITY_ERROR]
    warns = [item for item in issues if item.severity == SEVERITY_WARN]
    lines = [f"技能校验：{len(files)} 个技能，{len(errors)} 个错误，{len(warns)} 个警告"]
    for path in files:
        lines.append(f"  - {path.parent.name}  ({path})")
    if not issues:
        lines.append("\n全部通过。")
        return "\n".join(lines)

    lines.append("")
    for item in issues:
        mark = "ERROR" if item.severity == SEVERITY_ERROR else "WARN "
        lines.append(f"  [{mark}] {item.skill} / {item.check}: {item.message}")
    return "\n".join(lines)


def run_check(strict: bool = False, today: date | None = None,
              code_dir: Path | None = None, skill_roots=None) -> int:
    files, issues = check_all(today=today, code_dir=code_dir, skill_roots=skill_roots)
    print(format_report(files, issues))
    has_error = any(item.severity == SEVERITY_ERROR for item in issues)
    if has_error:
        return 1
    if strict and issues:
        return 1
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(run_check(strict="--strict" in sys.argv))
