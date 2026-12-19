#!/usr/bin/env python3
"""cortexia_skill_improve — 技能改进建议

技能是模型的说明书，改错会持续误导所有后续调用，所以这里不自动改
SKILL.md，只把建议写到 待处理/ 里等人审。

触发：会话里真的调用过 skill 工具，之后每新增 3 条用户消息检查一次。
判断：让模型看技能正文 + 最近对话，只找用户对流程提出的新要求、偏好、
纠正，忽略一次性内容和技能已经写过的。

存储：.cortexia/skill_improve/state.json
产物：待处理/skill-improve-<技能>-YYYYMMDD-HHMM.md

用法:
    python cortexia_skill_improve.py --list
    python cortexia_skill_improve.py --show <报告路径>
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from cortexia_workspace import VAULT_DIR

STATE_NAME = "state.json"
REPORT_DIR = "待处理"
MIN_USER_MESSAGES_BETWEEN_CHECKS = 3
MAX_DIALOGUE_MESSAGES = 12
MAX_MESSAGE_CHARS = 700

SYSTEM_PROMPT = (
    "你在检查技能说明是否需要根据用户最近的反馈更新。"
    "只提真正通用的修改，不要因一次性的回答改流程。"
)

INSTRUCTION = """技能名：{name}

技能正文：
{body}

最近对话：
{dialogue}

只找用户对流程提出的新要求、偏好或纠正，例如"顺便也问我 X""不要做 Y"。
忽略一次性内容、闲聊，以及技能已经写过的规则。
输出 JSON 数组，元素格式：
{{"section":"对应哪一步或哪一节","change":"要加或改什么","reason":"哪句用户消息触发的"}}
没有值得改的就输出 []。"""


def _dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "skill_improve"


def state_path(root: str | Path | None = None) -> Path:
    return _dir(root) / STATE_NAME


def report_dir(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / REPORT_DIR


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _load_state(root: str | Path | None = None) -> dict:
    try:
        data = json.loads(state_path(root).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"sessions": {}}


def _save_state(data: dict, root: str | Path | None = None) -> None:
    _write_atomic(state_path(root),
                  json.dumps(data, ensure_ascii=False, indent=2))


def _safe(session_id: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(session_id or "")).strip("._")
    return s or "default"


def note_use(session_id: str, skill_name: str,
             root: str | Path | None = None) -> None:
    """记录一次技能调用。由工具执行层调用。"""
    name = (skill_name or "").strip()
    if not name:
        return
    state = _load_state(root)
    entry = state.setdefault("sessions", {}).setdefault(
        _safe(session_id), {"skills": {}})
    skills = entry.setdefault("skills", {})
    skills[name] = int(skills.get(name) or 0) + 1
    _save_state(state, root)


def _format_dialogue(history: list) -> tuple[str, int]:
    lines: list[str] = []
    user_count = 0
    for item in (history or [])[-MAX_DIALOGUE_MESSAGES:]:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        if role == "user":
            user_count += 1
        if len(content) > MAX_MESSAGE_CHARS:
            content = content[:MAX_MESSAGE_CHARS] + "…"
        lines.append(f"{'用户' if role == 'user' else '助手'}：{content}")
    return "\n\n".join(lines), user_count


def _parse_updates(raw: str) -> list[dict]:
    text = (raw or "").strip()
    if not text or text.startswith("ERROR:"):
        return []
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n", "", text)
        text = re.sub(r"\n```$", "", text)
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        match = re.search(r"\[.*\]", text, re.S)
        if not match:
            return []
        try:
            data = json.loads(match.group(0))
        except (json.JSONDecodeError, ValueError):
            return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        change = str(item.get("change") or "").strip()
        if not change:
            continue
        out.append({
            "section": str(item.get("section") or "").strip(),
            "change": change,
            "reason": str(item.get("reason") or "").strip(),
        })
    return out


def _render_report(skill_name: str, body: str, updates: list[dict],
                   dialogue: str, now: datetime) -> str:
    lines = [
        f"# 技能改进建议 · {skill_name}",
        "",
        f"- 生成时间：{now.isoformat(timespec='minutes')}",
        f"- 建议条数：{len(updates)}",
        "",
        "## 建议",
        "",
    ]
    for index, item in enumerate(updates, 1):
        section = item["section"] or "(未指定小节)"
        lines.append(f"### {index}. {section}")
        lines.append(f"- 改：{item['change']}")
        if item["reason"]:
            lines.append(f"- 原因：{item['reason']}")
        lines.append("")
    lines.extend([
        "## 原始对话片段",
        "",
        dialogue or "(none)",
        "",
        "## 当前技能正文",
        "",
        "```markdown",
        body.strip(),
        "```",
        "",
        "人工确认后再改 skills/<name>/SKILL.md，改完跑 "
        "`python cortexia-ai.py skill check`。",
    ])
    return "\n".join(lines).rstrip() + "\n"


def maybe_suggest(session_id: str, history: list, call_llm,
                  root: str | Path | None = None,
                  now: datetime | None = None,
                  force: bool = False) -> dict:
    """检查技能是否需要更新。call_llm(system, user) -> str。"""
    if not call_llm:
        return {"skipped": "no_llm"}
    state = _load_state(root)
    key = _safe(session_id)
    entry = (state.get("sessions") or {}).get(key) or {}
    skills = entry.get("skills") or {}
    if not skills:
        return {"skipped": "no_skill"}

    dialogue, user_count = _format_dialogue(history)
    if not dialogue:
        return {"skipped": "empty"}
    last_count = int(entry.get("user_count") or 0)
    if not force and user_count - last_count < MIN_USER_MESSAGES_BETWEEN_CHECKS:
        return {"skipped": "gate"}

    try:
        from cortexia_skills import discover_skills, load_skill_body
    except Exception:
        return {"skipped": "skills_unavailable"}

    known = discover_skills()
    results = []
    for skill_name in sorted(skills):
        if skill_name not in known:
            continue
        body = load_skill_body(skill_name, known)
        if not body:
            continue
        raw = call_llm(SYSTEM_PROMPT, INSTRUCTION.format(
            name=skill_name, body=body[:6000], dialogue=dialogue))
        updates = _parse_updates(raw)
        if not updates:
            continue
        digest = hashlib.sha1(
            json.dumps(updates, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]
        if entry.get("last_hash") == digest:
            continue
        stamp = (now or datetime.now())
        target = report_dir(root) / (
            f"skill-improve-{skill_name}-{stamp.strftime('%Y%m%d-%H%M')}.md")
        _write_atomic(target, _render_report(
            skill_name, body, updates, dialogue, stamp))
        entry["last_hash"] = digest
        results.append({"skill": skill_name, "updates": len(updates),
                        "report": str(target)})

    entry["user_count"] = user_count
    entry["checked_at"] = (now or datetime.now()).isoformat(timespec="seconds")
    state.setdefault("sessions", {})[key] = entry
    _save_state(state, root)
    return {"skills": results}


def list_reports(root: str | Path | None = None) -> list[str]:
    folder = report_dir(root)
    if not folder.exists():
        return []
    return [str(p) for p in sorted(folder.glob("skill-improve-*.md"))]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="技能改进建议")
    parser.add_argument("--list", action="store_true", help="列出已生成的建议")
    parser.add_argument("--show", help="打印某份建议")
    args = parser.parse_args(argv)

    if args.list:
        for path in list_reports():
            print(path)
        return 0
    if args.show:
        print(Path(args.show).read_text(encoding="utf-8"))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
