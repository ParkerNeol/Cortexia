#!/usr/bin/env python3
"""cortexia_semantic_recall — 语义召回

关键词召回对不上口语：用户说"想前女友"，链首是"春节防破防预案"、"草率分手
心理闭环"，一个词都对不上，召回率为 0。但语义能一眼看出该捞哪几篇。

做法：把链尾目录（标题 + 摘要截断）喂给 fast 档 LLM，让它选相关编号。

调用频率由调用方决定：cortexia_api 现在把它当记忆主路径，每轮都跑，
短追问复用上一轮结果。is_new_topic 保留给仍需要话题门控的调用方。

新话题判定（任一满足）：
  - 会话第一轮
  - 上一条用户消息距现在超过 TOPIC_GAP_SECONDS
  - 当前消息和上一条用户消息的字符二元组 Jaccard 相似度 < TOPIC_SHIFT_JACCARD

失败一律返回空：语义召回不能拖垮聊天。
"""

from __future__ import annotations

import json
import re
import time

# 距上一条用户消息超过这么久，视为新话题
TOPIC_GAP_SECONDS = 180
# 与上一条用户消息的二元组相似度低于这个值，视为话题切换
TOPIC_SHIFT_JACCARD = 0.12
# 短于这个字数的消息视为追问，不单独触发语义召回（"想她这个人"跟在
# "想前女友啊"后面是同一话题，不该再花一次 LLM 调用）
FOLLOWUP_MAX_CHARS = 8
# 目录里每条摘要截断长度：太长会撑爆 prompt，太短模型看不出主题
CATALOG_SUMMARY_CHARS = 60
# 最多返回几条
MAX_RESULTS = 5
# 目录超过这个条数时分批（当前规模远小于此，留作扩展）
CATALOG_BATCH = 400

SYSTEM_PROMPT = (
    "你是记忆检索器。给定用户消息和记忆目录，选出与消息语义相关的记忆编号。"
    "只输出 JSON 数组，例如 [3,17]。没有相关记忆就输出 []。"
    "宁缺毋滥：只选真正相关的，不要凑数。"
)


def _bigrams(text: str) -> set[str]:
    text = re.sub(r"\s+", "", text or "")
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def is_new_topic(message: str, last_message: str, last_at: float,
                 now: float | None = None) -> bool:
    """判断当前消息是否开启了一个新话题。"""
    if not last_message:
        return True
    now = time.time() if now is None else now
    if now - last_at >= TOPIC_GAP_SECONDS:
        return True
    # 短追问不单独触发：上一轮刚召回过，同一话题的短句继续用那批记忆
    if len(re.sub(r"\s+", "", message or "")) <= FOLLOWUP_MAX_CHARS:
        return False
    return _jaccard(_bigrams(message), _bigrams(last_message)) < TOPIC_SHIFT_JACCARD


def _build_catalog(tails: list) -> tuple[str, list]:
    """构造 (目录文本, 按目录顺序排列的链尾列表)。"""
    ordered = sorted(tails, key=lambda t: t.title)
    lines = []
    for i, t in enumerate(ordered):
        summary = (t.summary or "").strip().replace("\n", " ")[:CATALOG_SUMMARY_CHARS]
        lines.append(f"{i}. {t.title}" + (f"：{summary}" if summary else ""))
    return "\n".join(lines), ordered


def _parse_ids(text: str, upper: int) -> list[int]:
    """从模型输出里抠出编号列表。容忍 ```json 包裹和多余文字。"""
    match = re.search(r"\[[^\]]*\]", text or "")
    if not match:
        return []
    try:
        ids = json.loads(match.group(0))
    except (json.JSONDecodeError, ValueError):
        ids = [int(n) for n in re.findall(r"\d+", match.group(0))]
    out: list[int] = []
    for n in ids:
        try:
            n = int(n)
        except (TypeError, ValueError):
            continue
        if 0 <= n < upper and n not in out:
            out.append(n)
    return out


def _hub_members(text: str, tails: list, exclude: set[str] | None = None) -> list:
    """同生活面的链尾。向量检索擅长语义近邻，捞不回"减脂餐→补剂"这类
    语境补全，用分面成员兜住；分类结果通常已被预取缓存，几乎零成本。"""
    exclude = exclude or set()
    try:
        from cortexia_chain import ChainGraph
        from cortexia_hubs import classify_query

        names = classify_query(text)
        if not names:
            return []
        graph = ChainGraph()
        by_kw = {h.keyword: hid for hid, h in graph.heads.items()
                 if h.kind == "hub"}
        ids: set[str] = set()
        for name in names:
            hid = by_kw.get(f"簇:{name}")
            if hid:
                ids.update(graph.head_to_tail.get(hid, ()))
        return [t for t in tails if t.id in ids and t.id not in exclude]
    except Exception:
        return []


def select_tails(message: str, tails: list, call_llm,
                 recently_surfaced: list[str] | None = None) -> list:
    """让 LLM 从链尾里挑出与消息相关的。

    call_llm(system_prompt, user_prompt) -> str：由调用方注入（避免本模块
    依赖带连字符的 cortexia-ai.py）。

    recently_surfaced：最近几轮已经注入过的标题。只作为软提示，让模型优先
    挑没提过的记忆，不缩小候选集合——Cortexia 的记忆块只拼进当前轮提示，
    跨轮硬排除会丢上下文。
    """
    message = (message or "").strip()
    if not message or not tails:
        return []
    # 先向量检索缩小候选：链尾上千条时目录不再无限膨胀；检索不可用就用全量
    candidates = tails
    try:
        from cortexia_embeddings import retrieve_tails

        picked = retrieve_tails(message, tails)
        if picked:
            picked_ids = {t.id for t in picked}
            candidates = picked + _hub_members(message, tails, exclude=picked_ids)
    except Exception:
        candidates = tails
    catalog, ordered = _build_catalog(candidates)
    hint = ""
    if recently_surfaced:
        shown = "、".join(recently_surfaced[:20])
        hint = (f"\n\n最近几轮已经提过：{shown}。"
                "如果它们仍与当前消息相关，可以继续选；否则优先选没提过的。")
    user_prompt = (
        f"记忆目录：\n{catalog}\n\n"
        f"用户消息：{message}{hint}\n\n"
        f"相关记忆编号："
    )
    try:
        raw = call_llm(SYSTEM_PROMPT, user_prompt)
    except Exception:
        return []
    if not raw or raw.startswith("ERROR:"):
        return []
    ids = _parse_ids(raw, len(ordered))[:MAX_RESULTS]
    return [ordered[i] for i in ids]


def _tail_age(t) -> str:
    """取链尾年龄标签，失败返回空串。"""
    try:
        label = getattr(t, "age_label", "")
        if label:
            return str(label)
    except Exception:
        pass
    try:
        from cortexia_chain import memory_age_label
        return memory_age_label(getattr(t, "created_at", "") or "")
    except Exception:
        return ""


def format_context(tails: list, ref_for=None) -> str:
    """把选中的链尾格式化成注入文本。

    ref_for(tail) -> str：可选句柄分配器。返回 m1 这类句柄时在行首标注，
    模型后续可以用 memory_open 取全文。不传或返回空则不标注。
    """
    if not tails:
        return ""
    lines = ["你已有的相关记忆（语义匹配，可直接引用）："]
    if ref_for is not None:
        lines[0] = "你已有的相关记忆（语义匹配；行首 [mN] 是记忆句柄）："
    for t in tails:
        ref = ""
        if ref_for is not None:
            try:
                ref = str(ref_for(t) or "").strip()
            except Exception:
                ref = ""
        summary = (t.summary or "").strip()[:120]
        age = _tail_age(t)
        tag = f"（{age}）" if age else ""
        prefix = f"[{ref}] " if ref else ""
        lines.append(f"- {prefix}{t.title}{tag}"
                     + (f"：{summary}" if summary else ""))
    return "\n".join(lines)
