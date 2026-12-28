#!/usr/bin/env python3
"""cortexia_session_memory — 会话内记忆

会话进行中每几轮增量维护一份结构化笔记，解决两个问题：

  1. 长会话历史窗口只有 12K 字符，早期上下文会被截掉；
  2. 进程崩溃或切走时，只有结束后的三层提取能救，进行中的进展会丢。

分工：
  - 三层提取：会话结束后落 L3/L2/L1，写链图；
  - 这里：会话途中写一份临时笔记，只保留目标、进展、用户要求、未决问题。
    不写链图、不进事实层，供续接和恢复使用。

存储：.cortexia/session_memory/<session>.md
状态：.cortexia/session_memory/state.json

用法:
    python cortexia_session_memory.py --show <session_id>
    python cortexia_session_memory.py --update <session_id> --history <json文件>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from datetime import datetime
from pathlib import Path

from cortexia_workspace import VAULT_DIR

STATE_NAME = "state.json"
MIN_SESSION_MESSAGES = 8       # 至少 4 轮才第一次写
MIN_MESSAGES_BETWEEN_UPDATES = 6   # 之后每新增 3 轮更新一次
MAX_SOURCE_MESSAGES = 16       # 喂给模型的最近消息条数
MAX_MESSAGE_CHARS = 800
MAX_NOTES_CHARS = 2400
MAX_STATE_SESSIONS = 200

SYSTEM_PROMPT = (
    "你是会话笔记整理器。只根据给定材料更新笔记，不补充材料里没有的信息。"
    "输出 Markdown，固定四节，每节用短条目。"
)

UPDATE_INSTRUCTION = """已有笔记：
{previous}

最近对话：
{dialogue}

请输出更新后的完整笔记，四节：
## 目标与当前进展
## 用户明确要求与纠正
## 已确认的事实与结论
## 未决问题与下一步

规则：
- 合并旧笔记与新对话，过时内容直接删掉，不要写"之前提到"这类历史叙述。
- 用户明确纠正过的东西必须保留，写清楚"不要做什么"。
- 材料里没有的不要编。
- 控制在 40 行以内，只输出笔记本身。"""

_local = threading.Lock()
_updating: set[str] = set()


def _base(root: str | Path | None = None) -> Path:
    return Path(root or VAULT_DIR) / ".cortexia" / "session_memory"


def _safe(session_id: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(session_id or "")).strip("._")
    return s or "default"


def notes_path(session_id: str, root: str | Path | None = None) -> Path:
    return _base(root) / f"{_safe(session_id)}.md"


def state_path(root: str | Path | None = None) -> Path:
    return _base(root) / STATE_NAME


def _read_state(root: str | Path | None = None) -> dict:
    try:
        data = json.loads(state_path(root).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {"sessions": {}}


def _write_state(data: dict, root: str | Path | None = None) -> None:
    sessions = data.get("sessions")
    if isinstance(sessions, dict) and len(sessions) > MAX_STATE_SESSIONS:
        ordered = sorted(
            sessions.items(),
            key=lambda item: str(item[1].get("updated_at") or ""),
            reverse=True,
        )[:MAX_STATE_SESSIONS]
        data["sessions"] = dict(ordered)
    _write_atomic(state_path(root), json.dumps(data, ensure_ascii=False, indent=2))


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def load(session_id: str, root: str | Path | None = None) -> str:
    try:
        return notes_path(session_id, root).read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _format_dialogue(history: list, limit: int = MAX_SOURCE_MESSAGES) -> str:
    lines: list[str] = []
    for item in (history or [])[-limit:]:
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


def _clean_notes(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n", "", text)
        text = re.sub(r"\n```$", "", text)
    text = text.strip()
    if not text.startswith("#"):
        text = "# 会话笔记\n\n" + text
    lines = text.splitlines()
    if len(lines) > 60:
        lines = lines[:60]
    text = "\n".join(lines).strip()
    if len(text) > MAX_NOTES_CHARS:
        text = text[:MAX_NOTES_CHARS].rstrip() + "\n…（已截断）"
    return text


def should_update(session_id: str, history: list,
                  root: str | Path | None = None, force: bool = False) -> bool:
    count = len(history or [])
    if count < MIN_SESSION_MESSAGES:
        return False
    if force:
        return True
    state = _read_state(root)
    entry = (state.get("sessions") or {}).get(_safe(session_id)) or {}
    last = int(entry.get("messages") or 0)
    return count - last >= MIN_MESSAGES_BETWEEN_UPDATES


def update(session_id: str, history: list, call_llm,
           root: str | Path | None = None, force: bool = False,
           now: datetime | None = None) -> dict:
    """更新会话笔记。call_llm(system, user) -> str。"""
    if not call_llm or not should_update(session_id, history, root, force):
        return {"skipped": "gate"}
    key = _safe(session_id)
    with _local:
        if key in _updating:
            return {"skipped": "busy"}
        _updating.add(key)
    try:
        previous = load(session_id, root) or "(none)"
        dialogue = _format_dialogue(history)
        if not dialogue:
            return {"skipped": "empty"}
        user_prompt = UPDATE_INSTRUCTION.format(
            previous=previous[-MAX_NOTES_CHARS:], dialogue=dialogue)
        raw = call_llm(SYSTEM_PROMPT, user_prompt)
        if not raw or raw.startswith("ERROR:"):
            return {"skipped": "llm"}
        notes = _clean_notes(raw)
        if not notes:
            return {"skipped": "empty_notes"}
        _write_atomic(notes_path(session_id, root), notes + "\n")
        stamp = (now or datetime.now()).isoformat(timespec="seconds")
        state = _read_state(root)
        state.setdefault("sessions", {})[key] = {
            "messages": len(history or []),
            "updated_at": stamp,
        }
        _write_state(state, root)
        return {"updated": True, "chars": len(notes), "messages": len(history or [])}
    finally:
        with _local:
            _updating.discard(key)


def save_raw(session_id: str, notes: str,
             root: str | Path | None = None) -> bool:
    """直接落盘一份已整理好的笔记（不走门控、不调 LLM）。

    给上下文压缩用：把压缩时产出的累积笔记写回会话笔记文件，这样压缩摘要
    本身成为可复用、可注入、可恢复的会话记忆，而不是一次性的丢弃摘要。
    """
    text = _clean_notes(notes or "")
    if not text:
        return False
    _write_atomic(notes_path(session_id, root), text + "\n")
    stamp = datetime.now().isoformat(timespec="seconds")
    state = _read_state(root)
    entry = (state.get("sessions") or {}).get(_safe(session_id)) or {}
    entry["updated_at"] = stamp
    state.setdefault("sessions", {})[_safe(session_id)] = entry
    _write_state(state, root)
    return True


def context(session_id: str, root: str | Path | None = None,
            max_chars: int = 900) -> str:
    """注入用的短版本：只在中途笔记存在且非空时返回。"""
    notes = load(session_id, root)
    if not notes:
        return ""
    if len(notes) > max_chars:
        notes = notes[:max_chars].rstrip() + "…"
    return "本次会话中途笔记（较早上下文，供续接）：\n" + notes


def clear(session_id: str, root: str | Path | None = None) -> None:
    try:
        notes_path(session_id, root).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return
    state = _read_state(root)
    (state.get("sessions") or {}).pop(_safe(session_id), None)
    _write_state(state, root)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="会话内记忆")
    parser.add_argument("--show", metavar="SESSION_ID", help="打印某会话的笔记")
    parser.add_argument("--update", metavar="SESSION_ID", help="手动更新（需 --history）")
    parser.add_argument("--history", help="历史 JSON 文件，列表元素含 role/content")
    parser.add_argument("--clear", metavar="SESSION_ID", help="删除某会话的笔记")
    args = parser.parse_args(argv)

    if args.show:
        print(load(args.show) or "(empty)")
        return 0
    if args.clear:
        clear(args.clear)
        print("cleared")
        return 0
    if args.update:
        if not args.history:
            print("需要 --history")
            return 2
        history = json.loads(Path(args.history).read_text(encoding="utf-8"))
        from cortexia_session_extract import _call_llm
        stats = update(args.update, history, _call_llm, force=True)
        print(json.dumps(stats, ensure_ascii=False))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
