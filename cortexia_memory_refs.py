#!/usr/bin/env python3
"""cortexia_memory_refs — 会话内记忆句柄

召回文本里给每条记忆挂一个短句柄（m1、m2…），模型后续用 memory_open 按
句柄取全文和关联链首，不用复述标题或猜 session_id。

句柄只在一个聊天会话内有效：同一目标在同一会话里始终拿到同一个句柄，
进程重启或会话清空后失效。失效时调用方应退回 memory_search 重新查。
"""

from __future__ import annotations

import threading
from collections import OrderedDict

# 同时保留多少个会话的目录；聊天会话开得很频繁时防止无限增长
MAX_SESSIONS = 64

_lock = threading.RLock()
_catalogs: "OrderedDict[str, dict]" = OrderedDict()


def _catalog(session_id: str) -> dict | None:
    sid = str(session_id or "").strip()
    if not sid:
        return None
    cat = _catalogs.get(sid)
    if cat is None:
        cat = {"by_target": {}, "by_ref": {}, "next": 1}
        _catalogs[sid] = cat
        while len(_catalogs) > MAX_SESSIONS:
            _catalogs.popitem(last=False)
    else:
        _catalogs.move_to_end(sid)
    return cat


def normalize_ref(ref: str) -> str:
    """接受 m3 / M3 / 3 三种写法，统一成 m3。非法返回空串。"""
    text = str(ref or "").strip().lower()
    if not text:
        return ""
    if text.startswith("m"):
        text = text[1:]
    if not text.isdigit():
        return ""
    number = int(text)
    return f"m{number}" if number >= 1 else ""


def register(session_id: str, kind: str, target_id: str,
             title: str = "", meta: dict | None = None) -> str:
    """给一个记忆目标分配会话内句柄。同一目标重复注册返回原句柄。

    kind: tail（链图链尾）或 note（知识笔记，按相对路径读正文）。
    没有 session_id 时返回空串，调用方不要把空句柄写进提示词。
    """
    tid = str(target_id or "").strip()
    if not tid:
        return ""
    with _lock:
        cat = _catalog(session_id)
        if cat is None:
            return ""
        key = (str(kind or "tail"), tid)
        ref = cat["by_target"].get(key)
        if ref:
            return ref
        ref = f"m{cat['next']}"
        cat["next"] += 1
        desc = {
            "ref": ref,
            "kind": key[0],
            "target_id": tid,
            "title": str(title or ""),
        }
        if meta:
            desc.update(meta)
        cat["by_target"][key] = ref
        cat["by_ref"][ref] = desc
        return ref


def resolve(session_id: str, ref: str) -> dict | None:
    """按句柄取描述；不存在返回 None。不创建新目录。"""
    normalized = normalize_ref(ref)
    sid = str(session_id or "").strip()
    if not normalized or not sid:
        return None
    with _lock:
        cat = _catalogs.get(sid)
        if cat is None:
            return None
        _catalogs.move_to_end(sid)
        desc = cat["by_ref"].get(normalized)
        return dict(desc) if desc else None


def clear(session_id: str) -> None:
    """会话结束时清空目录，避免残留句柄被误用。"""
    sid = str(session_id or "").strip()
    if not sid:
        return
    with _lock:
        _catalogs.pop(sid, None)
