#!/usr/bin/env python3
"""cortexia-application / problem_classifier — 问题类型分类器

Spec A.1: 将用户查询分为 5 类问题类型:
    - fact:      事实查询 — 直接回答,不涉及 LLM 推理
    - operation: 操作型 — 需调用 localclaw 执行设备操作
    - diagnosis: 诊断型 — 需多步排查找到根因
    - decision:  决策型 — 需对比/权衡多个选项
    - creation:  创造型 — 需跨云团组合新方案

优先级匹配: operation -> diagnosis -> decision -> creation -> fact (默认).

依赖:
    - re (std-lib)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal, Optional


# ===========================================================================
# Data — 分类结果
# ===========================================================================

@dataclass
class ProblemClassification:
    """一次问题分类的结果.

    Attributes:
        type:                 问题类型
        confidence:           置信度 (0~1)
        primary_cloud:        当前激活的主云团 ID
        requires_localclaw:   是否需要 localclaw 执行 (仅 operation 型)
        permission_level:     所需权限级别
        required_knowledge_types: 需要检索的知识类型
    """
    type: Literal["fact", "operation", "diagnosis", "decision", "creation"]
    confidence: float = 0.0
    primary_cloud: str = ""
    requires_localclaw: bool = False
    permission_level: Literal["readonly", "confirmed", "autonomous"] = "confirmed"
    required_knowledge_types: list = field(default_factory=lambda: ["知识", "经验"])


# ===========================================================================
# Constants — 云团类型关键词 (用于 operation 降级判断)
# ===========================================================================

_TECH_CLOUD_KEYWORDS = [
    "git", "python", "linux", "编程", "开发", "技术",
    "算法", "架构", "测试", "部署",
]
"""技术型云团关键词 — 命中后 operation 若无具体对象则降级为 fact."""

_DAILY_CLOUD_KEYWORDS = [
    "日常", "工具", "应用", "工作流", "快捷",
]
"""日常型云团关键词 (当前未使用, 后备)."""


_LLM_CLASSIFY_SYSTEM = """你是 Cortexia 的问题分类器。把用户查询分成五类之一，只输出 JSON：

{"type": "fact|operation|diagnosis|decision|creation", "requires_localclaw": true/false, "confidence": 0.0~1.0, "reason": "一句话"}

类型含义：
- fact：事实/知识查询，直接回答即可（"什么是 Git""解释一下 Fourier 变换"）
- operation：需要执行设备/软件操作（"打开计算器""帮我截屏""把这个文件另存为"）
- diagnosis：排查问题，找根因（"为什么 build 失败了""git push 被拒怎么解决"）
- decision：对比取舍、做选择（"Django 还是 FastAPI""该不该换工作"）
- creation：跨领域组合、产出新方案（"设计一个团队知识系统""规划这个项目的架构"）

规则：
- 用户虽然用了"怎么/如何"，但如果是在问知识而不是要求执行，归 fact。
- requires_localclaw 只在真的需要操作本机设备/软件时才为 true。
- 拿不准时用 fact，confidence 调低。
- 只输出 JSON，不要解释。"""

_TYPE_ALIASES = {
    "fact": "fact",
    "operation": "operation",
    "diagnosis": "diagnosis",
    "decision": "decision",
    "creation": "creation",
}


# ===========================================================================
# ProblemClassifier
# ===========================================================================

class ProblemClassifier:
    """根据用户查询文本, 分类为 5 种问题类型.

    使用优先级规则 + 正则匹配, 在无 LLM 调用的情况下快速判断.

    用法:
        classifier = ProblemClassifier(cfg={})
        result = classifier.classify("帮我打开计算器", session_context={"active_cloud": "日常工具"})
        # -> ProblemClassification(type="operation", confidence=0.75, requires_localclaw=True, ...)
    """

    # ---- 模式表: (正则表达式, 是否需要 localclaw) ----
    # 按优先级降序排列: operation > diagnosis > decision > creation

    _OP_PATTERNS: list[tuple[str, bool]] = [
        # 显式操作: 打开/启动/运行/执行等 + 具体对象
        (r"(打开|启动|运行|执行|点击|找到|移动|复制|删除|配置|部署|安装|关闭)\w*(应用|程序|文件|软件|页面|窗口|文档)?", True),
        # 请托操作: 帮我打开/运行/执行等
        (r"帮我\w*(打开|运行|执行|点击|操作|下载|上传|保存)", True),
        # 功能操作: 下载/上传/保存/打印等 + 对象
        (r"(下载|上传|保存|打印|截图|录制)\w*(文件|图片|视频|屏幕)?", True),
    ]

    _DIAG_PATTERNS: list[tuple[str, bool]] = [
        (r"(为什么|怎么)\w*(失败|报错|不工作|卡住|错误|异常|崩溃|拒绝|无法)", True),
        (r"(报错|错误|异常|失败|卡住|不工作|怎么解决|如何修复|解决方案|被拒|冲突)", True),
        (r"(error|exception|fail|crash|bug|issue|reject|denied)", True),
    ]

    _DEC_PATTERNS: list[tuple[str, bool]] = [
        (r"(选哪个|选择|对比|建议|推荐|优缺点|哪个更好|还是|vs)", False),
        (r"(比较|权衡|抉择|优劣|利弊)", False),
    ]

    _CRE_PATTERNS: list[tuple[str, bool]] = [
        (r"(设计|优化|改进|构建|创建|开发|方案|架构)\w*(方案|系统|框架|架构)?", False),
        (r"(怎么设计|如何构建|有什么想法|有没有更好的|如何组织)", False),
    ]

    def __init__(self, cfg: dict) -> None:
        """初始化分类器.

        Args:
            cfg: 全局配置字典 (当前仅用于扩展, 可传空 dict).
        """
        self.cfg = cfg

    # ---- Public API ----

    def classify(self, query: str, session_context: dict | None = None) -> ProblemClassification:
        """主分类入口.

        Args:
            query:            用户原始查询字符串.
            session_context:  可选上下文字典, 应包含 "active_cloud" 键.

        Returns:
            ProblemClassification 实例.
        """
        active_cloud = (session_context or {}).get("active_cloud", "")

        llm_result = self._llm_classify(query, active_cloud)
        if llm_result is not None:
            return llm_result

        qtype, conf, claw = self._keyword_classify(query)

        # 技术云团特殊处理: 抽象操作降级为事实
        if qtype == "operation" and self._get_tech_cloud(session_context):
            if not claw:  # 无具体操作对象 (如 "怎么学Git")
                qtype = "fact"
                conf = max(conf, 0.6)

        return ProblemClassification(
            type=qtype,
            confidence=conf,
            primary_cloud=active_cloud,
            requires_localclaw=claw,
        )

    def _llm_classify(self, query: str, active_cloud: str) -> ProblemClassification | None:
        """LLM 分类。未启用/失败返回 None，由关键词分类兜底。"""
        try:
            import cortexia_llm_ops as llm_ops

            if not llm_ops.enabled():
                return None
        except Exception:
            return None
        user = f"当前云团：{active_cloud or '无'}\n用户查询：{query}"
        data = llm_ops.call_operation_json("problem.classify", _LLM_CLASSIFY_SYSTEM, user)
        if not isinstance(data, dict):
            return None
        qtype = _TYPE_ALIASES.get(str(data.get("type", "")).strip().lower())
        if qtype is None:
            return None
        try:
            conf = float(data.get("confidence", 0.7))
        except (TypeError, ValueError):
            conf = 0.7
        conf = max(0.0, min(1.0, conf))
        claw = bool(data.get("requires_localclaw", False)) and qtype == "operation"
        return ProblemClassification(
            type=qtype,
            confidence=conf,
            primary_cloud=active_cloud,
            requires_localclaw=claw,
        )

    # ---- Internal: keyword classify ----

    def _keyword_classify(self, query: str) -> tuple[str, float, bool]:
        """基于关键词的正则分类.

        按 operation -> diagnosis -> decision -> creation 优先级匹配,
        首次命中即返回. 若无匹配则返回 ("fact", 0.5, False).

        Returns:
            (type, confidence, requires_localclaw) 三元组.
        """
        q = query.strip()
        if not q:
            return ("fact", 0.5, False)

        # 1) Operation (最高优先级)
        for pat, needs_claw in self._OP_PATTERNS:
            if re.search(pat, q):
                # 检查是否有具体操作对象: "打开 两个以上字符" 算有具体对象
                has_object = bool(re.search(r"(打开|启动|运行)\s*\S{2,}", q))
                if has_object or not needs_claw:
                    return ("operation", 0.75, needs_claw and has_object)

        # 2) Diagnosis
        for pat, _ in self._DIAG_PATTERNS:
            if re.search(pat, q):
                return ("diagnosis", 0.7, False)

        # 3) Decision
        for pat, _ in self._DEC_PATTERNS:
            if re.search(pat, q):
                return ("decision", 0.7, False)

        # 4) Creation
        for pat, _ in self._CRE_PATTERNS:
            if re.search(pat, q):
                return ("creation", 0.65, False)

        # 5) Fact (默认)
        return ("fact", 0.5, False)

    # ---- Internal: cloud context helpers ----

    @staticmethod
    def _get_tech_cloud(session_context: dict | None) -> bool:
        """检查当前活跃云团是否为技术型.

        若 session_context 为 None 或缺失 active_cloud, 返回 False.
        """
        if not session_context:
            return False
        active = (session_context.get("active_cloud") or "").lower()
        return any(kw in active for kw in _TECH_CLOUD_KEYWORDS)

    @staticmethod
    def _get_daily_cloud(session_context: dict | None) -> bool:
        """检查当前活跃云团是否为日常型 (保留备用)."""
        if not session_context:
            return False
        active = (session_context.get("active_cloud") or "").lower()
        return any(kw in active for kw in _DAILY_CLOUD_KEYWORDS)
