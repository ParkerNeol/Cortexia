#!/usr/bin/env python3
"""cortexia_memory_pack — 记忆包（Phase 0/1）

把召回候选整理成结构化记忆对象再注入，替换裸文本拼接，并在注入前做
一致性/时效闸门：
  - 时效：lifecycle=task 且已过期 → stale，不当作事实用
  - 冲突：同主题两条 active 事实相似度落在改口区间 → conflict，成对提示
  - 置信：candidate / inferred → tentative，显式标注"未经确认"
  - 硬约束：含默认/必须/禁止等词的记 hard，单独放"必须遵守"块

同时承担"本轮注入了哪些记忆"的收集（begin_turn / stash / note_tail /
take_surfaced），供应用追踪（cortexia_memory_usage）归因。

事实读取复用 cortexia_session_extract.collect_facts；本模块只做分层与标注，
不重复实现选文件逻辑。任何异常都降级为空，不影响聊天。
"""

from __future__ import annotations

import datetime
import math
import threading

_lock = threading.RLock()

# 硬约束关键词：命中即视为"必须遵守"，进单独区块并纳入 finalize 检查
_HARD_MARKERS = ("默认", "必须", "禁止", "不要", "不得", "只能", "务必",
                 "优先", "一律", "记得", "千万", "绝不能", "绝不要")

# 本轮召回收集：session_id -> {"message": str, "items": [ {...} ]}
_SURFACED: dict[str, dict] = {}
_MAX_SESSIONS = 64


# ---------------------------------------------------------------------------
# 结构化 + 闸门
# ---------------------------------------------------------------------------

def _today() -> str:
    return datetime.date.today().strftime("%Y-%m-%d")


def _is_hard(fact: dict) -> bool:
    text = str(fact.get("text") or "")
    return any(m in text for m in _HARD_MARKERS)


def _status_of(fact: dict, today: str) -> str:
    if fact.get("candidate"):
        return "tentative"
    if fact.get("lifecycle") == "task" and fact.get("expires") and fact["expires"] < today:
        return "stale"
    if str(fact.get("confidence") or "") == "inferred":
        return "tentative"
    return "active"


def _to_item(fact: dict) -> dict:
    today = _today()
    return {
        "memory_id": str(fact.get("id") or ""),
        "kind": "fact",
        "topic": str(fact.get("topic") or ""),
        "title": str(fact.get("topic") or ""),
        "usable": str(fact.get("text") or ""),
        "text": str(fact.get("text") or ""),
        "confidence": str(fact.get("confidence") or ""),
        "lifecycle": str(fact.get("lifecycle") or "long"),
        "expires": str(fact.get("expires") or ""),
        "date": str(fact.get("date") or ""),
        "hard": _is_hard(fact),
        "status": _status_of(fact, today),
        "conflicts_with": [],
    }


def annotate(items: list[dict]) -> list[dict]:
    """对事实项做冲突检测：同主题两条 active 相似度落 [0.5, dedup) 记为矛盾。"""
    try:
        import cortexia_session_extract as se

        sim = se._fact_similarity
        threshold = float(se.FACT_DEDUP_THRESHOLD)
    except Exception:
        return items
    by_topic: dict[str, list[dict]] = {}
    for it in items:
        by_topic.setdefault(it.get("topic") or "", []).append(it)
    for group in by_topic.values():
        actives = [x for x in group if x.get("status") == "active"]
        for i in range(len(actives)):
            for j in range(i + 1, len(actives)):
                a, b = actives[i], actives[j]
                try:
                    s = sim(a["text"], b["text"])
                except Exception:
                    continue
                if 0.5 <= s < threshold:
                    a["status"] = "conflict"
                    b["status"] = "conflict"
                    a["conflicts_with"].append(b["memory_id"])
                    b["conflicts_with"].append(a["memory_id"])
    return items


def render_facts(items: list[dict]) -> str:
    """把结构化事实渲染成三块文本：必须遵守 / 可用 / 待定矛盾。"""
    hard = [i for i in items if i.get("hard") and i.get("status") == "active"]
    soft = [i for i in items if not i.get("hard") and i.get("status") == "active"]
    pending = [i for i in items if i.get("status") in ("tentative", "conflict", "stale")]
    blocks: list[str] = []
    if hard:
        lines = ["【必须遵守（来自历史记忆，除非用户明确改变，否则按此执行）】"]
        for it in hard:
            lines.append(f"- {it['text']}")
        blocks.append("\n".join(lines))
    if soft:
        lines = ["关于用户的已知事实（来自历史会话，可直接使用）："]
        for it in soft:
            lines.append(f"- {it['text']}")
        blocks.append("\n".join(lines))
    if pending:
        lines = ["【待定记忆（不确定或存在矛盾，使用前先向用户确认）】"]
        for it in pending:
            tag = {"tentative": "未确认",
                   "conflict": "与另一条记忆矛盾，请先确认哪个准",
                   "stale": "可能已过期"}.get(it.get("status"), "")
            lines.append(f"- {it['text']}（{tag}）")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def build_facts(message: str, session_id: str = "") -> tuple[str, list[dict]]:
    """选事实 → 结构化 → 闸门 → 渲染；同时把事实项记进本轮 surfaced 收集。"""
    try:
        import cortexia_session_extract as se

        raw = se.collect_facts(se.FACTS_DIR, message)
    except Exception:
        raw = []
    if not raw:
        return "", []
    items = annotate([_to_item(f) for f in raw])
    if session_id:
        stash(session_id, message, items)
    return render_facts(items), items


def constraint_misses(items: list[dict], answer: str) -> list[str]:
    """finalize 检查：硬约束记忆的关键词没出现在回答里 → 记为疑似未遵守。"""
    from cortexia_memory_usage import _key_tokens

    doc = (answer or "").lower()
    misses: list[str] = []
    for it in items:
        if not it.get("hard") or it.get("status") != "active":
            continue
        mid = str(it.get("memory_id") or "")
        if not mid:
            continue
        toks = _key_tokens(str(it.get("text") or ""))
        if not toks:
            continue
        # 硬约束要"像样地被体现"才算遵守：至少一半关键词出现，避免"电容"
        # 这种泛词命中就误判为遵守了"禁止钽电容"。
        hit = sum(1 for t in toks if t in doc)
        need = max(1, math.ceil(len(toks) * 0.5))
        if hit < need:
            misses.append(mid)
    return misses


# ---------------------------------------------------------------------------
# 本轮 surfaced 收集（供应用追踪归因）
# ---------------------------------------------------------------------------

def begin_turn(session_id: str, message: str) -> None:
    sid = str(session_id or "").strip()
    if not sid:
        return
    with _lock:
        _SURFACED[sid] = {"message": message, "items": []}
        while len(_SURFACED) > _MAX_SESSIONS:
            _SURFACED.pop(next(iter(_SURFACED)))


def _slot(session_id: str, message: str) -> dict:
    sid = str(session_id or "").strip()
    slot = _SURFACED.get(sid)
    if slot is None or slot.get("message") != message:
        slot = {"message": message, "items": []}
        _SURFACED[sid] = slot
        while len(_SURFACED) > _MAX_SESSIONS:
            _SURFACED.pop(next(iter(_SURFACED)))
    return slot


def stash(session_id: str, message: str, items: list[dict]) -> None:
    if not session_id:
        return
    with _lock:
        slot = _slot(session_id, message)
        seen = {i.get("memory_id") for i in slot["items"]}
        for it in items:
            mid = it.get("memory_id")
            if mid and mid not in seen:
                slot["items"].append(it)
                seen.add(mid)


def note_tail(session_id: str, message: str, tail) -> None:
    """把一条链尾登记进本轮 surfaced（tail 为 ChainTail 对象或 dict）。"""
    if not session_id:
        return
    try:
        if isinstance(tail, dict):
            mid = tail.get("id") or tail.get("tail_id") or ""
            title = tail.get("title") or ""
            summary = tail.get("summary") or tail.get("content") or ""
        else:
            mid = getattr(tail, "id", "") or ""
            title = getattr(tail, "title", "") or ""
            summary = getattr(tail, "summary", "") or getattr(tail, "content", "") or ""
        if not mid:
            return
        item = {"memory_id": str(mid), "kind": "tail", "title": str(title),
                "usable": str(summary)[:200], "status": "active"}
        stash(session_id, message, [item])
    except Exception:
        pass


def take_surfaced(session_id: str, message: str | None = None) -> list[dict]:
    sid = str(session_id or "").strip()
    if not sid:
        return []
    with _lock:
        slot = _SURFACED.pop(sid, None)
    if not slot:
        return []
    return list(slot.get("items") or [])
