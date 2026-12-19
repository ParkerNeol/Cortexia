#!/usr/bin/env python3
"""cortexia_skills — 技能系统

技能是"按需加载的操作手册"：平时只把 name + 一句话描述放进系统提示，
模型需要时才读正文。这样工具和长指令不会一次性占满上下文。

目录约定（按优先级，靠前的同名技能胜出）：
    skills/<name>/SKILL.md
    .claude/skills/<name>/SKILL.md

SKILL.md 的 frontmatter：
    name:        必填，kebab-case
    description: 必填，一句话说明何时使用
    enables:     可选，加载后额外开放的工具名列表

设计参考 DeepSeek Harness 的 skill 系统（渐进披露 + 目录注入）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from cortexia_frontmatter import parse_frontmatter
from cortexia_workspace import VAULT_DIR

# 技能跟着代码走（安装版在 resources 里），不跟数据目录走
CODE_DIR = Path(__file__).resolve().parent
SKILL_ROOTS = (
    CODE_DIR / "skills",
    VAULT_DIR / "skills",
    CODE_DIR / ".claude" / "skills",
)
DESCRIPTION_MAX_CHARS = 300
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: Path
    enables: tuple[str, ...] = field(default_factory=tuple)


def _scan_root(root: Path) -> dict[str, Skill]:
    found: dict[str, Skill] = {}
    if not root.is_dir():
        return found
    for entry in sorted(root.iterdir()):
        if entry.is_dir():
            skill_file = entry / "SKILL.md"
        elif entry.suffix.lower() == ".md":
            skill_file = entry
        else:
            continue
        if not skill_file.is_file():
            continue
        skill = _parse_skill(skill_file)
        if skill is not None and skill.name not in found:
            found[skill.name] = skill
    return found


def _parse_skill(path: Path) -> Skill | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    meta, _body = parse_frontmatter(text)
    name = str(meta.get("name") or "").strip()
    description = str(meta.get("description") or "").strip()
    if not name or not description:
        return None
    if not _NAME_RE.match(name):
        return None

    enables_raw = meta.get("enables") or []
    if isinstance(enables_raw, str):
        enables_raw = [item.strip() for item in enables_raw.split(",") if item.strip()]
    enables = tuple(str(item).strip() for item in enables_raw if str(item).strip())

    return Skill(
        name=name,
        description=description[:DESCRIPTION_MAX_CHARS],
        path=path,
        enables=enables,
    )


def discover_skills() -> dict[str, Skill]:
    """扫描所有技能根目录，靠前的根目录同名技能优先。"""
    merged: dict[str, Skill] = {}
    for root in SKILL_ROOTS:
        for name, skill in _scan_root(root).items():
            merged.setdefault(name, skill)
    return merged


def skill_catalog_prompt(skills: dict[str, Skill] | None = None) -> str:
    """生成注入系统提示的技能清单。没有技能时返回空串。"""
    skills = skills if skills is not None else discover_skills()
    if not skills:
        return ""
    lines = [
        "可用技能（需要时调用 skill 工具读取完整说明，不要只凭描述猜测做法）：",
    ]
    for name in sorted(skills):
        lines.append(f"- {name}: {skills[name].description}")
    return "\n".join(lines)


def load_skill_body(name: str, skills: dict[str, Skill] | None = None) -> str | None:
    """读取技能正文。不存在时返回 None。"""
    skills = skills if skills is not None else discover_skills()
    skill = skills.get((name or "").strip())
    if skill is None:
        return None
    try:
        text = skill.path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    _meta, body = parse_frontmatter(text)
    return body.strip()


def enabled_tools_for(name: str, skills: dict[str, Skill] | None = None) -> tuple[str, ...]:
    """技能声明的额外工具。"""
    skills = skills if skills is not None else discover_skills()
    skill = skills.get((name or "").strip())
    return skill.enables if skill else ()


SKILL_TOOL_SCHEMA = {
    "name": "skill",
    "description": (
        "Load the full instructions for a skill. Call it before acting on a task "
        "that names or clearly matches a skill in the available skills list."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "The exact skill name from the available skills list.",
            }
        },
        "required": ["name"],
    },
}
