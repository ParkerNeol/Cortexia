#!/usr/bin/env python3
"""cortexia-application / application_chain — 运用链生成器

Spec A.3: 根据问题类型,将激活的知识组织成结构化输出.

纯数据结构层 — 无 LLM 调用,无文件 I/O.
包含四类结构化输出的 dataclass + dict 序列化/反序列化工具.

- 操作型: StepChain / Step
- 诊断型: DiagnosisTree / Branch / Solution
- 决策型: DecisionMatrix / AdversarialFusion
- 创造型: CrossCloudCreation / Component
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Optional


# ===========================================================================
# 操作型: StepChain
# ===========================================================================

@dataclass
class Step:
    """单步操作. tool 为 None 表示纯信息步骤(无需执行)."""
    id: str
    description: str
    tool: Optional[str] = None          # "localclaw.click", "localclaw.type", "run", ...
    parameters: dict = field(default_factory=dict)
    expected_output: str = ""
    rollback: Optional[str] = None      # 回滚方法描述
    requires_confirmation: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> Step:
        """从 dict 构建 Step,兼容缺失可选字段."""
        return cls(
            id=str(data.get("id", "")),
            description=str(data.get("description", "")),
            tool=data.get("tool"),  # keep None if absent
            parameters=data.get("parameters", {}),
            expected_output=str(data.get("expected_output", "")),
            rollback=data.get("rollback"),
            requires_confirmation=bool(data.get("requires_confirmation", False)),
        )


@dataclass
class StepChain:
    """操作步骤链,包含主方案与回退方案."""
    steps: list[Step]
    fallback_plan: Optional[StepChain] = None

    def to_dict(self) -> dict:
        result: dict = {"steps": [s.to_dict() for s in self.steps]}
        if self.fallback_plan is not None:
            result["fallback_plan"] = self.fallback_plan.to_dict()
        return result

    @classmethod
    def from_dict(cls, data: dict) -> StepChain:
        """从 dict 构建 StepChain."""
        raw_steps = data.get("steps", [])
        steps = [Step.from_dict(s) for s in raw_steps if isinstance(s, dict)]
        raw_fallback = data.get("fallback_plan")
        fallback = StepChain.from_dict(raw_fallback) if isinstance(raw_fallback, dict) else None
        return cls(steps=steps, fallback_plan=fallback)


# ===========================================================================
# 诊断型: DiagnosisTree
# ===========================================================================

@dataclass
class Solution:
    """诊断终结节点: 一个具体的解决方案."""
    description: str
    source: str = ""                    # [[笔记名]]

    def to_dict(self) -> dict:
        return {"description": self.description, "source": self.source}

    @classmethod
    def from_dict(cls, data: dict) -> Solution:
        return cls(
            description=str(data.get("description", "")),
            source=str(data.get("source", "")),
        )


@dataclass
class Branch:
    """排查树分支节点. if_true / if_false 可以是 Branch 或 Solution."""
    condition: str
    check_command: Optional[str] = None   # 验证命令
    check_tool: Optional[str] = None      # "localclaw.run" 等
    if_true: Optional[Branch | Solution] = None
    if_false: Optional[Branch | Solution] = None
    knowledge_source: str = ""

    def to_dict(self) -> dict:
        result: dict = {"condition": self.condition}
        if self.check_command is not None:
            result["check_command"] = self.check_command
        if self.check_tool is not None:
            result["check_tool"] = self.check_tool
        if self.if_true is not None:
            result["if_true"] = _branch_or_solution_to_dict(self.if_true)
        if self.if_false is not None:
            result["if_false"] = _branch_or_solution_to_dict(self.if_false)
        if self.knowledge_source:
            result["knowledge_source"] = self.knowledge_source
        return result

    @classmethod
    def from_dict(cls, data: dict) -> Branch:
        return cls(
            condition=str(data.get("condition", "")),
            check_command=data.get("check_command"),
            check_tool=data.get("check_tool"),
            if_true=_parse_branch_or_solution(data.get("if_true")),
            if_false=_parse_branch_or_solution(data.get("if_false")),
            knowledge_source=str(data.get("knowledge_source", "")),
        )


def _branch_or_solution_to_dict(node: Branch | Solution) -> dict:
    """将 Branch 或 Solution 统一序列化为 dict."""
    if isinstance(node, Branch):
        return {"__type__": "branch", **node.to_dict()}
    return {"__type__": "solution", **node.to_dict()}


def _parse_branch_or_solution(data: dict | None) -> Branch | Solution | None:
    """从 dict 解析 Branch 或 Solution."""
    if not isinstance(data, dict):
        return None
    node_type = data.pop("__type__", None) if "__type__" in data else None
    # Heuristic: if it has "condition" key, it's a Branch; otherwise Solution
    if node_type == "branch" or "condition" in data:
        return Branch.from_dict(data)
    return Solution.from_dict(data)


@dataclass
class DiagnosisTree:
    """排查树 — 根节点为问题描述,分支构成树状排查逻辑."""
    root: str                           # 问题描述
    branches: list[Branch]

    def to_dict(self) -> dict:
        return {
            "root": self.root,
            "branches": [b.to_dict() for b in self.branches],
        }

    @classmethod
    def from_dict(cls, data: dict) -> DiagnosisTree:
        raw_branches = data.get("branches", [])
        branches = [Branch.from_dict(b) for b in raw_branches if isinstance(b, dict)]
        return cls(
            root=str(data.get("root", "")),
            branches=branches,
        )


# ===========================================================================
# 决策型: DecisionMatrix
# ===========================================================================

@dataclass
class AdversarialPro:
    """对抗融合 — 正方论点."""
    argument: str
    evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"argument": self.argument, "evidence": self.evidence}

    @classmethod
    def from_dict(cls, data: dict) -> AdversarialPro:
        return cls(
            argument=str(data.get("argument", "")),
            evidence=list(data.get("evidence", [])),
        )


@dataclass
class AdversarialCon:
    """对抗融合 — 反方论点."""
    argument: str
    risks: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"argument": self.argument, "risks": self.risks}

    @classmethod
    def from_dict(cls, data: dict) -> AdversarialCon:
        return cls(
            argument=str(data.get("argument", "")),
            risks=list(data.get("risks", [])),
        )


@dataclass
class AdversarialFusion:
    """对抗融合结果: 正反双方论点 + 融合裁决."""
    pro_args: list[AdversarialPro] = field(default_factory=list)
    con_args: list[AdversarialCon] = field(default_factory=list)
    ruling: str = ""                    # "如果 X 则选 A,否则选 B"

    def to_dict(self) -> dict:
        return {
            "pro_args": [p.to_dict() for p in self.pro_args],
            "con_args": [c.to_dict() for c in self.con_args],
            "ruling": self.ruling,
        }

    @classmethod
    def from_dict(cls, data: dict) -> AdversarialFusion:
        raw_pros = data.get("pro_args", [])
        raw_cons = data.get("con_args", [])
        return cls(
            pro_args=[AdversarialPro.from_dict(p) for p in raw_pros if isinstance(p, dict)],
            con_args=[AdversarialCon.from_dict(c) for c in raw_cons if isinstance(c, dict)],
            ruling=str(data.get("ruling", "")),
        )


@dataclass
class DecisionMatrix:
    """决策矩阵 — 多维度加权评估 + 对抗融合."""
    options: list[str]
    dimensions: list[str]
    scores: dict                       # option -> dimension -> score (0-5)
    weights: dict                      # dimension -> weight (0-1)
    fusion: Optional[AdversarialFusion] = None
    recommendation: str = ""
    conditions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        result: dict = {
            "options": self.options,
            "dimensions": self.dimensions,
            "scores": self.scores,
            "weights": self.weights,
            "recommendation": self.recommendation,
            "conditions": self.conditions,
        }
        if self.fusion is not None:
            result["fusion"] = self.fusion.to_dict()
        return result

    @classmethod
    def from_dict(cls, data: dict) -> DecisionMatrix:
        raw_fusion = data.get("fusion")
        fusion = AdversarialFusion.from_dict(raw_fusion) if isinstance(raw_fusion, dict) else None
        return cls(
            options=list(data.get("options", [])),
            dimensions=list(data.get("dimensions", [])),
            scores=data.get("scores", {}),
            weights=data.get("weights", {}),
            fusion=fusion,
            recommendation=str(data.get("recommendation", "")),
            conditions=list(data.get("conditions", [])),
        )


# ===========================================================================
# 创造型: CrossCloudCreation
# ===========================================================================

@dataclass
class Component:
    """创造型方案中的一个组件,标注其知识来源."""
    knowledge_id: str                   # [[笔记名]]
    source_cloud: str                   # 来源云团
    role: str                           # 在本方案中的作用

    def to_dict(self) -> dict:
        return {
            "knowledge_id": self.knowledge_id,
            "source_cloud": self.source_cloud,
            "role": self.role,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Component:
        return cls(
            knowledge_id=str(data.get("knowledge_id", "")),
            source_cloud=str(data.get("source_cloud", "")),
            role=str(data.get("role", "")),
        )


@dataclass
class CrossCloudCreation:
    """跨云团组合方案 — 创造型输出的结构化表示."""
    components: list[Component]
    synthesis: str                      # 组合方案描述
    novelty_score: float = 0.0          # 跨云团链接数
    novelty: bool = False               # True if no precedent

    def to_dict(self) -> dict:
        return {
            "components": [c.to_dict() for c in self.components],
            "synthesis": self.synthesis,
            "novelty_score": self.novelty_score,
            "novelty": self.novelty,
        }

    @classmethod
    def from_dict(cls, data: dict) -> CrossCloudCreation:
        raw_components = data.get("components", [])
        components = [Component.from_dict(c) for c in raw_components if isinstance(c, dict)]
        return cls(
            components=components,
            synthesis=str(data.get("synthesis", "")),
            novelty_score=float(data.get("novelty_score", 0.0)),
            novelty=bool(data.get("novelty", False)),
        )


# ===========================================================================
# 工厂方法 — 顶层统一接口
# ===========================================================================

def step_chain_from_dict(data: dict) -> StepChain:
    """从 dict 构建 StepChain (为 LLM YAML/JSON 输出提供入口)."""
    return StepChain.from_dict(data)


def diagnosis_tree_from_dict(data: dict) -> DiagnosisTree:
    """从 dict 构建 DiagnosisTree."""
    return DiagnosisTree.from_dict(data)


def decision_matrix_from_dict(data: dict) -> DecisionMatrix:
    """从 dict 构建 DecisionMatrix."""
    return DecisionMatrix.from_dict(data)


def cross_cloud_creation_from_dict(data: dict) -> CrossCloudCreation:
    """从 dict 构建 CrossCloudCreation."""
    return CrossCloudCreation.from_dict(data)


def step_chain_to_dict(chain: StepChain) -> dict:
    """序列化 StepChain 为 dict (供执行器使用)."""
    return chain.to_dict()
