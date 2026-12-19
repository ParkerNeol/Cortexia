#!/usr/bin/env python3
"""cortexia_away_summary — 离开回来摘要

用户切走一段时间再回来时，用 1-3 句话说清"刚才在做什么、下一步是什么"，
比让用户自己翻消息强。不做状态汇报，不复述提交记录。

输入优先级：会话内记忆（更早的上下文）+ 最近 30 条消息。
结果按消息数缓存，同一段对话只生成一次。

存储：.cortexia/away_summary/<session>.json

用法:
    python cortexia_away_summary.py --show <session_id>
    python cortexia_away_summary.py --build <session_id> --history <json>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from cortexia_workspace import VAULT_DIR

CACHE_NAME = "away_summary"
RECENT_MESSAGES = 30
MAX_MESSAGE_CHARS = 600
MAX_SUMMARY_CHARS = 200

SYSTEM_PROMPT = (
    "你用一两句话帮用户接上刚才的对话。只根据材料，不编造。"
)

INSTRUCTION = """{memory}用户刚离开一段时间，现在回来了。写 1-2 句，总共不超过 80 字：
- 第一句说高层任务：他在做什么，不要讲实现细节；
- 第二句说具体的下一步。
不要列清单，不要讲风险分析，不要复述助手原话。
只输出这两句，不要引号、不要标题。"""


def _base(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / CACHE_NAME


def _safe(session_id: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(session_id or "")).strip("._")
    return s or "default"


def cache_path(session_id: str, root: str | Path | None = None) -> Path:
    return _base(root) / f"{_safe(session_id)}.json"


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _read_cache(session_id: str, root: str | Path | None = None) -> dict:
    try:
        data = json.loads(cache_path(session_id, root).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _format_dialogue(history: list) -> str:
    lines: list[str] = []
    for item in (history or [])[-RECENT_MESSAGES:]:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        if role not in ("user", "assistant"):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        if len(content) > MAX_MESSAGE_CHARS:
            content = content[:MAX_MESSAGE_CHARS] + "…"
        lines.append(f"{'用户' if role == 'user' else '助手'}：{content}")
    return "\n\n".join(lines)


def _clean(raw: str) -> str:
    text = (raw or "").strip()
    if not text or text.startswith("ERROR:"):
        return ""
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n", "", text)
        text = re.sub(r"\n```$", "", text)
    text = text.strip().strip('"').strip("“”").strip()
    if len(text) > MAX_SUMMARY_CHARS:
        text = text[:MAX_SUMMARY_CHARS].rstrip() + "…"
    return text


def build(session_id: str, history: list, call_llm,
          root: str | Path | None = None, force: bool = False,
          now: datetime | None = None) -> str:
    """生成或复用离开回来摘要。call_llm(system, user) -> str。"""
    if not call_llm or not history:
        return ""
    cached = _read_cache(session_id, root)
    if (not force and cached.get("messages") == len(history)
            and cached.get("summary")):
        return str(cached["summary"])

    dialogue = _format_dialogue(history)
    if not dialogue:
        return ""
    memory = ""
    try:
        from cortexia_session_memory import load as load_notes

        notes = load_notes(session_id, root)
        if notes:
            memory = f"会话中途笔记：\n{notes[:1500]}\n\n"
    except Exception:
        memory = ""

    raw = call_llm(SYSTEM_PROMPT,
                   INSTRUCTION.format(memory=memory) + "\n\n最近对话：\n" + dialogue)
    summary = _clean(raw)
    if not summary:
        return ""
    _write_atomic(
        cache_path(session_id, root),
        json.dumps({
            "messages": len(history),
            "summary": summary,
            "at": (now or datetime.now()).isoformat(timespec="seconds"),
        }, ensure_ascii=False, indent=2),
    )
    return summary


def cached(session_id: str, root: str | Path | None = None) -> str:
    return str(_read_cache(session_id, root).get("summary") or "")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="离开回来摘要")
    parser.add_argument("--show", metavar="SESSION_ID", help="打印缓存")
    parser.add_argument("--build", metavar="SESSION_ID", help="生成（需 --history）")
    parser.add_argument("--history", help="历史 JSON 文件，列表元素含 role/content")
    args = parser.parse_args(argv)

    if args.show:
        print(cached(args.show) or "(empty)")
        return 0
    if args.build:
        if not args.history:
            print("需要 --history")
            return 2
        history = json.loads(Path(args.history).read_text(encoding="utf-8"))
        from cortexia_session_extract import _call_llm

        print(build(args.build, history, _call_llm, force=True) or "(empty)")
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
