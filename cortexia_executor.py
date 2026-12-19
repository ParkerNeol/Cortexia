# cortexia_executor.py — 脑-手闭环统一执行入口 (Spec §4)
#
# 整合知识运用引擎(脑) 与 LocalClaw(手) 的完整闭环:
#   意图解析 → 问题分类 → 知识激活 → 运用链生成 → LocalClaw执行(如需) → 验证 → 固化

import sys
from pathlib import Path
from typing import Optional

from cortexia_application.problem_classifier import ProblemClassifier, ProblemClassification
from cortexia_application.knowledge_activator import KnowledgeActivator, ActivationResult
from cortexia_application.application_chain import (
    StepChain, DiagnosisTree, DecisionMatrix, CrossCloudCreation,
    step_chain_from_dict, diagnosis_tree_from_dict,
)


class ExecutionResult:
    """执行结果，包含响应文本和副作用产物。"""

    def __init__(self, response: str = "", type: str = "fact",
                 artifacts: any = None, error: str = "",
                 activated_knowledge_count: int = 0,
                 total_candidates: int = 0):
        self.response = response
        self.type = type  # fact / operation / diagnosis / decision / creation
        self.artifacts = artifacts
        self.error = error
        self.activated_knowledge_count = activated_knowledge_count
        self.total_candidates = total_candidates


class CortexiaExecutor:
    """脑-手闭环统一执行器。

    用法:
        executor = CortexiaExecutor(vault_dir, cfg)
        result = executor.process("打开 Obsidian 搜索材料力学", {"active_cloud": "日常"})
        print(result.response)
    """

    def __init__(self, vault_dir: Path, cfg: dict = None):
        self.vault_dir = vault_dir
        self.cfg = cfg or {}
        self.classifier = ProblemClassifier(self.cfg)
        self.activator = KnowledgeActivator(vault_dir, self.cfg)
        self._localclaw = None  # 延迟加载

    @property
    def localclaw(self):
        """延迟加载 LocalClawExecutor。"""
        if self._localclaw is None:
            try:
                from cortexia_localclaw.executor import LocalClawExecutor
                self._localclaw = LocalClawExecutor(self.vault_dir)
            except ImportError as e:
                self._localclaw = None  # 未安装依赖时可用纯知识模式
        return self._localclaw

    def _generate_plan(self, classification: ProblemClassification,
                       knowledge: ActivationResult, query: str) -> dict:
        """根据问题类型生成运用计划。

        对于操作型: 生成 StepChain（可直接执行或供 LLM 细化）。
        对于诊断型: 生成 DiagnosisTree。
        对于其他类型: 生成纯知识计划。
        """
        if classification.type == "operation":
            # 生成基础步骤链框架
            steps = []
            if classification.requires_localclaw:
                steps.append({
                    "id": "1", "description": "截图确认当前桌面状态",
                    "tool": "localclaw.screenshot", "parameters": {},
                    "expected_output": "桌面可见", "requires_confirmation": False,
                })
                steps.append({
                    "id": "last",
                    "description": "操作完成，截图验证结果",
                    "tool": "localclaw.screenshot", "parameters": {},
                    "expected_output": "操作结果可见", "requires_confirmation": False,
                })
            return {
                "type": "step_chain",
                "steps": steps,
                "knowledge_context": [k.path for k in knowledge.activated[:3]],
                "requires_localclaw": classification.requires_localclaw,
            }

        elif classification.type == "diagnosis":
            return {
                "type": "diagnosis_tree",
                "root": query,
                "branches": [],
                "knowledge_context": [k.path for k in knowledge.activated[:5]],
                "requires_localclaw": False,
            }

        elif classification.type == "decision":
            return {
                "type": "decision",
                "options": [],
                "knowledge_context": [k.path for k in knowledge.activated[:6]],
                "requires_localclaw": False,
            }

        elif classification.type == "creation":
            return {
                "type": "creation",
                "knowledge_context": [k.path for k in knowledge.activated[:8]],
                "requires_localclaw": False,
            }

        else:  # fact
            return {
                "type": "fact",
                "knowledge_context": [k.path for k in knowledge.activated[:5]],
                "requires_localclaw": False,
            }

    def _verify(self, plan: dict, claw_result) -> dict:
        """验证执行结果。"""
        if not claw_result or not hasattr(claw_result, 'steps'):
            return {"verified": True, "score": 0.5}

        success_count = sum(1 for s in claw_result.steps if s.success)
        total = len(claw_result.steps)
        return {
            "verified": total > 0 and success_count == total,
            "score": success_count / max(total, 1),
        }

    def _generate_response(self, plan: dict, knowledge: ActivationResult,
                           classification: ProblemClassification) -> str:
        """生成面向用户的响应文本。"""
        lines = []
        ptype_map = {
            "fact": "  事实型", "operation": "  操作型",
            "diagnosis": "  诊断型", "decision": "  决策型", "creation": "  创造型",
        }
        lines.append(ptype_map.get(classification.type, "  未知"))
        if classification.primary_cloud:
            lines.append(f"  当前云团: {classification.primary_cloud}")

        if knowledge.activated:
            lines.append(f"  关联知识: {len(knowledge.activated)} 条")
            for k in knowledge.activated[:3]:
                lines.append(f"    · {k.title} (评分: {k.score:.2f})")

        if plan.get("requires_localclaw"):
            steps = plan.get("steps", [])
            if len(steps) > 2:
                lines.append(f"  操作步骤: {len(steps)} 步（需设备控制权限）")
                lines.append(f"    1. {steps[0]['description']}")
                lines.append(f"    ...")
                lines.append(f"    {len(steps)}. {steps[-1]['description']}")
            else:
                lines.append(f"  步骤链准备就绪")

        lines.append(f"\n  知识候选: {knowledge.total_candidates} 条")
        if knowledge.discarded > 0:
            lines.append(f"  已过滤低分: {knowledge.discarded} 条")

        return "\n".join(lines)

    def process(self, user_input: str, session_context: dict = None) -> ExecutionResult:
        """统一处理入口：分类 → 激活 → 规划 → 执行(可选) → 验证 → 固化。

        Args:
            user_input: 用户输入文本。
            session_context: 会话上下文，包含 active_cloud、recent_queries 等。

        Returns:
            ExecutionResult 包含响应文本和类型。
        """
        session_context = session_context or {}

        # 1. 问题分类
        classification = self.classifier.classify(user_input, session_context)

        # 2. 知识激活
        knowledge = self.activator.activate(
            user_input, classification, session_context
        )

        # 3. 生成运用计划
        plan = self._generate_plan(classification, knowledge, user_input)

        # 4. 判断是否需要 LocalClaw
        if plan.get("requires_localclaw") and classification.requires_localclaw:
            if not self.localclaw:
                return ExecutionResult(
                    response=(
                        "该操作需要设备控制权限和 pyautogui/PIL/cv2 支持。\n"
                        "输入 /authorize claw 授权，或安装依赖后重试。"
                    ),
                    type="permission_request",
                )

            # 执行闭环
            try:
                claw_result = self.localclaw.execute_chain(plan)
            except Exception as e:
                return ExecutionResult(
                    response=f"设备控制执行失败: {e}",
                    type="operation", error=str(e),
                )

            # 验证
            verification = self._verify(plan, claw_result)

            # 固化
            try:
                self._solidify(plan, claw_result, verification, user_input)
            except Exception:
                pass

            response = self._format_claw_result(plan, claw_result, verification)
            return ExecutionResult(
                response=response, type="operation", artifacts=claw_result,
                activated_knowledge_count=len(knowledge.activated),
                total_candidates=knowledge.total_candidates,
            )

        # 5. 纯知识型：直接生成回答
        response = self._generate_response(plan, knowledge, classification)

        # 6. 固化（知识型也记录，但不需要 claw 日志）
        try:
            self._solidify(plan, None, None, user_input)
        except Exception:
            pass

        return ExecutionResult(
            response=response, type=classification.type,
            activated_knowledge_count=len(knowledge.activated),
            total_candidates=knowledge.total_candidates,
        )

    def _format_claw_result(self, plan: dict, claw_result, verification: dict) -> str:
        """格式化设备控制执行结果为人类可读文本。"""
        lines = ["  操作型", ""]
        if hasattr(claw_result, 'steps'):
            for i, step in enumerate(claw_result.steps, 1):
                icon = "✓" if step.success else "✗"
                lines.append(f"  {icon} 步骤 {i}: {step.success}")
                if step.error:
                    lines.append(f"    错误: {step.error}")
        lines.append("")
        if verification.get("verified"):
            lines.append("  ✓ 验证通过")
        else:
            lines.append(f"  ⚠ 验证评分: {verification.get('score', 0):.1%}")
        return "\n".join(lines)

    def _solidify(self, plan: dict, claw_result, verification: dict,
                  user_input: str):
        """将执行结果固化为经验（调用 result_solidifier）。"""
        try:
            from cortexia_application.result_solidifier import ResultSolidifier
            solidifier = ResultSolidifier(self.vault_dir)
            solidifier.solidify(
                query=user_input,
                plan=plan,
                claw_result=claw_result,
                verification=verification,
            )
        except Exception:
            pass  # 固化失败不影响主流程
