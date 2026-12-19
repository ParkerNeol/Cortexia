#!/usr/bin/env python3
"""cortexia-application / knowledge_activator — 知识激活器

Spec A.2: 从云团检索结果中, 根据多维度评分筛选最相关的知识.

评分维度及权重:
    - similarity:   语义相似度 (0.30) — 来自检索引擎的原始评分
    - recency:      时效性     (0.25) — 基于文件修改时间衰减
    - profile_match:用户画像匹配 (0.20) — 当前为固定值 0.5, 待接入画像模块
    - success_rate: 历史成功率 (0.15) — 来自笔记 frontmatter 的 confidence × activation_count
    - cross_domain: 跨域信号   (0.10) — 笔记中 wikilink 数量

按问题类型分别保留 Top-K:
    fact=5, operation=8, diagnosis=10, decision=6, creation=8

依赖:
    - cortexia_note_search.NoteSearcher
    - cortexia_frontmatter.parse_frontmatter
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional


# ===========================================================================
# Data — 激活的知识单元
# ===========================================================================

@dataclass
class ActivatedKnowledge:
    """单条激活的知识笔记.

    Attributes:
        path:          相对于 vault 的笔记路径
        title:         笔记标题 (文件名 stem)
        note_type:     笔记类型 (知识/经验/...)
        score:         综合评分 (0~1)
        similarity:    语义相似度子分数
        recency:       时效性子分数
        profile_match: 用户画像匹配子分数
        success_rate:  历史成功率子分数
        cross_domain:  跨域信号子分数
        source_cloud:  来源云团
        position:      在云团中的位置 (core/inner/outer/diffuse)
        snippet:       内容摘要片段
    """
    path: str
    title: str
    note_type: str = "知识"
    score: float = 0.0
    similarity: float = 0.0
    recency: float = 0.0
    profile_match: float = 0.0
    success_rate: float = 0.0
    cross_domain: float = 0.0
    source_cloud: str = ""
    position: str = "diffuse"
    snippet: str = ""


@dataclass
class ActivationResult:
    """一次知识激活的结果.

    Attributes:
        query:           原始查询字符串
        activated:       激活的知识列表 (已排序, 已截断 Top-K)
        total_candidates:候选总数 (检索引擎返回)
        discarded:       因低于评分阈值而丢弃的数量
    """
    query: str = ""
    activated: list = field(default_factory=list)
    total_candidates: int = 0
    discarded: int = 0


# ===========================================================================
# Constants — 评分参数
# ===========================================================================

# 各维度权重 (总和 = 1.0)
_WEIGHTS: dict[str, float] = {
    "similarity": 0.30,
    "recency": 0.25,
    "profile": 0.20,
    "success_rate": 0.15,
    "cross_domain": 0.10,
}

# 不同类型 Top-K
_TOP_K: dict[str, int] = {
    "fact": 5,
    "operation": 8,
    "diagnosis": 10,
    "decision": 6,
    "creation": 8,
}

# 评分阈值 — 低于此值直接丢弃
_SCORE_THRESHOLD: float = 0.4

# 时效衰减参数: 每月衰减 0.03
_RECENCY_DECAY_PER_MONTH: float = 0.03


# ===========================================================================
# KnowledgeActivator
# ===========================================================================

class KnowledgeActivator:
    """多维度知识激活器.

    从云团检索引擎获取候选笔记, 依次计算各维度子分数,
    加权汇总后按阈值过滤, 按问题类型截断 Top-K.

    用法:
        activator = KnowledgeActivator(vault_dir=Path("./vault"))
        result = activator.activate(
            query="如何配置 Git",
            classification=ProblemClassification(type="operation"),
        )
        for note in result.activated:
            print(note.title, note.score)
    """

    def __init__(self, vault_dir: Path, cfg: dict | None = None) -> None:
        """初始化激活器.

        Args:
            vault_dir: Obsidian vault 根目录.
            cfg:       可选配置字典, 可覆盖默认权重/阈值/Top-K (保留扩展).
        """
        self.vault_dir = Path(vault_dir).resolve()
        self.cfg = cfg or {}
        self._engine: object | None = None  # lazy import + init

    # ---- Public API ----

    def activate(
        self,
        query: str,
        classification: object | None = None,
        session_context: dict | None = None,
    ) -> ActivationResult:
        """执行知识激活: 检索 → 评分 → 过滤 → Top-K 截断.

        Args:
            query:           用户查询字符串.
            classification:  ProblemClassification 实例 (可选, 用于决定 Top-K).
            session_context: 会话上下文 dict (透传给检索引擎).

        Returns:
            ActivationResult — 包含激活后的知识列表.
        """
        engine = self._get_engine()
        try:
            result = engine.retrieve(query, context=session_context or {})
        except Exception:
            result = {"notes": []}

        candidates = result.get("notes", [])
        total = len(candidates)
        activated: list[ActivatedKnowledge] = []
        discarded = 0

        for note in candidates:
            note_path = note.get("path", "")
            if not note_path:
                discarded += 1
                continue

            # ---- 计算各维度子分数 ----
            sim = float(note.get("score", 0.5))
            rec = self._compute_recency(note_path)
            sr = self._compute_success_rate(note_path)
            cd = self._compute_cross_domain(note_path)
            profile = 0.5  # 固定值, 待接入用户画像模块后替换

            # ---- 加权综合评分 ----
            try:
                score = (
                    _WEIGHTS["similarity"] * sim
                    + _WEIGHTS["recency"] * rec
                    + _WEIGHTS["profile"] * profile
                    + _WEIGHTS["success_rate"] * sr
                    + _WEIGHTS["cross_domain"] * cd
                )
            except Exception:
                score = 0.0

            # ---- 阈值过滤 ----
            if score < _SCORE_THRESHOLD:
                discarded += 1
                continue

            activated.append(ActivatedKnowledge(
                path=note_path,
                title=Path(note_path).stem,
                note_type=str(note.get("type", "知识")),
                score=round(score, 4),
                similarity=round(sim, 4),
                recency=round(rec, 4),
                profile_match=round(profile, 4),
                success_rate=round(sr, 4),
                cross_domain=round(cd, 4),
                source_cloud=str(note.get("source_cloud", "")),
                position=str(note.get("position", "diffuse")),
                snippet=str(note.get("snippet", "")),
            ))

        # ---- 按综合评分降序排列, 截断 Top-K ----
        activated.sort(key=lambda x: x.score, reverse=True)

        # 从 classification 推断问题类型 (兼容 None)
        ptype = _infer_type(classification)
        top_k = _TOP_K.get(ptype, 5)
        activated = activated[:top_k]

        return ActivationResult(
            query=query,
            activated=activated,
            total_candidates=total,
            discarded=discarded,
        )

    # ---- Internal: engine lazy init ----

    def _get_engine(self) -> object:
        """延迟导入并初始化 NoteSearcher.

        懒加载避免启动时循环依赖.

        Returns:
            NoteSearcher 实例.
        """
        if self._engine is not None:
            return self._engine
        try:
            from cortexia_note_search import NoteSearcher
            self._engine = NoteSearcher(self.vault_dir)
        except ImportError:
            # 降级: 返回 null object, retrieve 返回空结果
            self._engine = _NullRetrievalEngine()
        return self._engine

    # ---- Internal: scoring ----

    def _compute_recency(self, note_path: str) -> float:
        """基于文件修改时间的时效性评分.

        公式: recency = max(0, min(1, 1 - months_since_update * 0.03))

        Args:
            note_path: 笔记相对路径.

        Returns:
            0~1 的时效性分数 (文件越新分越高).
        """
        fp = self.vault_dir / note_path
        if not fp.exists():
            return 0.5  # 默认中等
        try:
            mtime = fp.stat().st_mtime
            now = time.time()
            months = (now - mtime) / (30 * 86400)
            return max(0.0, min(1.0, 1.0 - months * _RECENCY_DECAY_PER_MONTH))
        except (OSError, ValueError):
            return 0.5

    def _compute_success_rate(self, note_path: str) -> float:
        """基于笔记 frontmatter 的历史成功率.

        公式: success_rate = confidence * (1 + activation_count * 0.1), 上限 1.0.

        Args:
            note_path: 笔记相对路径.

        Returns:
            0~1 的历史成功率.
        """
        fp = self.vault_dir / note_path
        if not fp.exists():
            return 0.5
        try:
            from cortexia_frontmatter import parse_frontmatter
            text = fp.read_text(encoding="utf-8")
            fm, _ = parse_frontmatter(text)
            conf = float(fm.get("confidence", 0) or 0)
            act = int(fm.get("activation_count", 0) or 0)
            return min(1.0, conf * (1.0 + act * 0.1))
        except Exception:
            return 0.5

    def _compute_cross_domain(self, note_path: str) -> float:
        """基于笔记中 wikilink 数量的跨域信号.

        公式: cross_domain = min(1, wikilink_count / 10)

        Args:
            note_path: 笔记相对路径.

        Returns:
            0~1 的跨域分数 (wikilink 越多分越高).
        """
        fp = self.vault_dir / note_path
        if not fp.exists():
            return 0.0
        try:
            text = fp.read_text(encoding="utf-8")
            links = re.findall(r"\[\[([^\]]+)\]\]", text)
            return min(1.0, len(links) / 10.0)
        except Exception:
            return 0.0


# ===========================================================================
# Helper — Null Object (检索引擎不可用时的降级)
# ===========================================================================

class _NullRetrievalEngine:
    """当 cortexia_note_search 不可导入时的空检索引擎.

    始终返回空结果, 避免 ImportError 传播到上层.
    """

    def retrieve(self, query: str, context: dict | None = None) -> dict:
        return {"notes": [], "clouds": [], "main_cloud": None}


# ===========================================================================
# Helper — 从 classification 提取类型
# ===========================================================================

def _infer_type(classification: object | None) -> str:
    """从 ProblemClassification 对象提取类型字符串.

    若 classification 为 None 或缺失 type 属性, 返回 "fact".
    """
    if classification is None:
        return "fact"
    try:
        return str(getattr(classification, "type", "fact"))
    except Exception:
        return "fact"
