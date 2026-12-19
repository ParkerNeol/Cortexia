#!/usr/bin/env python3
"""cortexia_prefetch — 八爪鱼预召回：语境站位 + 触手预取。

把对话想象成一只站在链图上的八爪鱼：
  - 站位 = 当前语境的链首激活质心（activation 分布）
  - 触手 = 从站位够得着的链尾（pre_recall）
  - 迁移 = 新语境和旧站位做动量加权，位移超过阈值才真正挪动

只有站位真的挪动时才重新预取，避免每轮都往上下文塞记忆（噪音）。
"""

import math
import re

# 动量：新语境占的比重。0.5 表示新旧各半，站位移动比语境慢一拍。
DRIFT_MOMENTUM = 0.5
# 位移阈值：1 - 余弦相似度。低于它视为同一话题的漂移，不触发预召回。
# 实测同一话题内 0.1~0.5，跨话题 0.9~1.0。
DRIFT_THRESHOLD = 0.75
# 预召回结果的最低得分（激活权重之和），低于它的链尾不注入。
PREFETCH_MIN_SCORE = 0.12
# 站位里保留的链首数上限。不截断的话，聊过几个话题后站位会摊成几十个
# 链首的均匀分布，新话题一来余弦相似度就被稀释成 0，永远判成迁移。
POSITION_MAX_HEADS = 12


def _distance(a: dict, b: dict) -> float:
    """两个激活分布的欧氏距离。"""
    if not a and not b:
        return 0.0
    return math.sqrt(sum((a.get(k, 0.0) - b.get(k, 0.0)) ** 2
                         for k in set(a) | set(b)))


def _cosine(a: dict, b: dict) -> float:
    """两个激活分布的余弦相似度，范围 0~1（激活非负，不会为负）。"""
    if not a or not b:
        return 0.0
    dot = sum(v * b.get(k, 0.0) for k, v in a.items())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


def _blend(old: dict, new: dict, momentum: float) -> dict:
    """按动量把新激活混进旧站位，重新归一化，并只保留最强的若干链首。"""
    mixed: dict[str, float] = {}
    for k, v in old.items():
        mixed[k] = mixed.get(k, 0.0) + (1.0 - momentum) * v
    for k, v in new.items():
        mixed[k] = mixed.get(k, 0.0) + momentum * v
    if len(mixed) > POSITION_MAX_HEADS:
        keep = sorted(mixed.items(), key=lambda kv: -kv[1])[:POSITION_MAX_HEADS]
        mixed = dict(keep)
    norm = sum(mixed.values())
    if norm <= 0:
        return {}
    return {k: v / norm for k, v in mixed.items()}


class PrefetchState:
    """一个会话的八爪鱼站位。"""

    def __init__(self):
        self.position: dict[str, float] = {}
        self.armed = True          # 还没预取过，第一轮直接触发
        self.last_tails: list[str] = []

    def update(self, act: dict[str, float]) -> tuple[dict, float, bool]:
        """吸收本轮激活，返回 (新站位, 位移, 是否触发预召回)。

        本轮没有任何激活时站位不动、也不触发（闲聊不该打断记忆）。
        位移用 1 - 余弦相似度：只看方向不看总量。欧氏距离会被"本轮命中
        链首多少"带偏——同一话题里多说一个词就被判成迁移，实测噪声太大。
        """
        if not act:
            return self.position, 0.0, False
        if not self.position:
            self.position = dict(act)
            self.armed = True
            return self.position, 1.0, True
        drift = 1.0 - _cosine(self.position, act)
        self.position = _blend(self.position, act, DRIFT_MOMENTUM)
        if drift >= DRIFT_THRESHOLD:
            self.armed = True
        return self.position, drift, self.armed


# 回指信号：用户明确在问"之前聊过的"，这时即使本轮没有新激活，
# 也值得用当前站位重新预取一次。
_RECALL_SIGNALS = (
    "之前", "上次", "以前", "还记得", "聊过", "说过", "那个", "继续",
    "接着", "回顾", "刚才",
)


def _is_recall_request(message: str) -> bool:
    return any(sig in message for sig in _RECALL_SIGNALS)


def _usable(tail) -> bool:
    """链尾值不值得注入：摘要得是真内容，不是空串或纯 [[链接]] 碎片。

    知识笔记链尾的摘要常常只有一行 wiki 链接，注入进去纯属噪音；
    但摘要写得实的笔记（大部分是）和会话链尾一样有用。
    所以按摘要质量过滤，不按 is_note 一刀切。
    """
    summary = (tail.summary or "").strip()
    if len(summary) < 20:
        return False
    # 去掉 [[...]] 和 markdown 标记后还剩多少实字
    stripped = re.sub(r"\[\[[^\]]*\]\]", "", summary)
    stripped = re.sub(r"[#*_>`\-\s\[\]()]", "", stripped)
    return len(stripped) >= 15


def prefetch(cg, state: PrefetchState, message: str,
             include_explicit_only: bool = False,
             top_k: int = 5,
             ref_for=None) -> tuple[str, list[dict]]:
    """给一条用户消息做预召回，返回 (注入文本, 召回结果)。

    站位没挪动或没有新链尾时返回空文本——不注入就是最好的降噪。
    ref_for(tail) -> str：可选句柄分配器，返回 m1 这类句柄时标注在行首。
    """
    act = cg.activation(message, include_explicit_only=include_explicit_only)
    position, drift, armed = state.update(act)
    if not position:
        return "", []
    # 本轮没有新激活时，只有用户明确回指才重新预取。否则触手继续搭着
    # 上一轮的链首，但不重复注入同样的内容。
    if not armed and not (not act and _is_recall_request(message)):
        return "", []

    spread = cg._diffuse_activation(position)
    # 多取一些再过滤：摘要质量差的链尾要剔掉，取 5 条可能一条都不剩。
    candidates = cg.pre_recall(spread, top_k=top_k * 6)
    results = [r for r in candidates
               if r["score"] >= PREFETCH_MIN_SCORE and _usable(r["tail"])][:top_k]
    state.armed = False

    recall_request = _is_recall_request(message)
    # 回指时用户就是要看同样的记忆，不按"新链尾"去重。
    fresh = results if recall_request else [
        r for r in results if r["tail_id"] not in state.last_tails]
    state.last_tails = [r["tail_id"] for r in results]
    if not fresh:
        return "", []

    # 措辞要明确"这是已知记忆"：写成"相关记忆"时模型会把它当成待检索的
    # 索引，回指场景下反而回答"链尾里没有这条"。写成"你已经记得"才当背景用。
    lines = ["你已有的相关记忆（语境迁移时自动带出，可直接引用）："]
    if ref_for is not None:
        lines[0] = "你已有的相关记忆（语境迁移时自动带出；行首 [mN] 是记忆句柄）："
    for r in fresh:
        tail = r["tail"]
        summary = (tail.summary or "")[:120]
        ref = ""
        if ref_for is not None:
            try:
                ref = str(ref_for(tail) or "").strip()
            except Exception:
                ref = ""
        prefix = f"[{ref}] " if ref else ""
        lines.append(f"- {prefix}{tail.title}{('：' + summary) if summary else ''}")
    return "\n".join(lines), fresh
