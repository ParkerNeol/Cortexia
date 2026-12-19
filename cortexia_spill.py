#!/usr/bin/env python3
"""cortexia_spill — 超大工具输出落盘

工具结果超过预算时，全文写进 workspace/.spill/<session>/，上下文里只留
头尾预览和一行路径提示。模型可以用 read_file 带 offset/limit 回读全文。

设计移植自 DeepSeek Harness 的 spill-policy：保留头尾、中间省略、给出可读路径。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

SPILL_DIR_NAME = ".spill"
HEAD_CHARS = 4_000
TAIL_CHARS = 1_000
MAX_NAME_CHARS = 40

_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_tool_name(tool_name: str) -> str:
    name = _SAFE_NAME.sub("_", (tool_name or "tool").strip()) or "tool"
    return name[:MAX_NAME_CHARS]


def spill_text(
    text: str,
    workspace_root: Path,
    session_id: str,
    tool_name: str,
    head_chars: int = HEAD_CHARS,
    tail_chars: int = TAIL_CHARS,
) -> str:
    """把超长文本落盘，返回给模型看的头尾预览 + 路径提示。

    落盘失败时退回原文本，绝不因为 spill 失败而丢内容。
    """
    if not text:
        return text

    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]
    filename = f"{_safe_tool_name(tool_name)}-{digest}.txt"

    try:
        target_dir = Path(workspace_root) / SPILL_DIR_NAME / _safe_session(session_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / filename
        if not target.exists():
            target.write_text(text, encoding="utf-8")
    except OSError:
        return text

    head = text[:head_chars]
    tail = text[-tail_chars:] if len(text) > head_chars + tail_chars else ""
    omitted = len(text) - len(head) - len(tail)

    relative = f"{SPILL_DIR_NAME}/{_safe_session(session_id)}/{filename}"
    notice = (
        f"\n\n[... 中间省略 {omitted} 字符，全文已保存到工作区 {relative}。"
        f"需要完整内容时用 read_file 带 offset/limit 读取，或用 grep_search 在其中搜索。]"
    )
    if tail:
        return f"{head}{notice}\n\n{tail}"
    return f"{head}{notice}"


def _safe_session(session_id: str) -> str:
    name = _SAFE_NAME.sub("_", (session_id or "default").strip()) or "default"
    return name[:MAX_NAME_CHARS]
