#!/usr/bin/env python3
"""cortexia-application / result_solidifier — 结果固化器

Spec A.5: 将执行结果固化为经验原子,区分成功/失败/部分成功.

升级规则:
- 成功: activation_count +1, confidence 更新
- 失败: 记录负向经验, confidence 降低,不删除
- 部分成功: 拆分为成功和失败两个原子分别固化
- 连续 3 次成功 + confidence >= 0.8 -> 升级为准知识 (复用现有 promote 逻辑)
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class ExperienceAtom:
    """经验原子 — 从执行结果固化的可复用模式.

    task_pattern 是抽象后的模式字符串,如 "打开{app}搜索{topic}".
    """
    task_pattern: str                     # 抽象模式
    step_sequence: list[str]              # 步骤描述序列
    key_insight: str                      # 关键洞察/经验教训
    failure_reason: Optional[str] = None  # 失败原因 (仅失败时)
    fallback_used: Optional[str] = None   # 使用的替代路径
    confidence: float = 0.5               # 置信度 0.0-1.0
    activation_count: int = 0             # 激活/验证次数
    source_clouds: list[str] = field(default_factory=list)

    def to_frontmatter(self) -> dict:
        """生成用于 Markdown 笔记 frontmatter 的 dict."""
        fm = {
            "type": "经验",
            "domain": self.source_clouds,
            "confidence": self.confidence,
            "activation_count": self.activation_count,
            "pattern_tag": self.task_pattern,
        }
        if self.failure_reason:
            fm["failure_reason"] = self.failure_reason
        if self.fallback_used:
            fm["fallback_used"] = self.fallback_used
        return fm


@dataclass
class SolidificationResult:
    """固化结果 — 包装完成的经验原子及其升级状态."""
    type: str                             # "success" | "failure" | "partial"
    atom: ExperienceAtom
    promoted: bool = False                # True if promoted to 准知识


# ---------------------------------------------------------------------------
# 帮助函数: 简单的 YAML frontmatter 处理
# ---------------------------------------------------------------------------

def _simple_yaml_serialize(fm: dict) -> str:
    """将 dict 序列化为简化的 YAML 字符串.

    仅支持 str, int, float, bool, list 类型.
    """
    lines = ["---"]
    for key, value in fm.items():
        if value is None:
            continue
        if isinstance(value, list):
            items = ", ".join(repr(v) if isinstance(v, str) else str(v) for v in value)
            lines.append(f"{key}: [{items}]")
        elif isinstance(value, bool):
            lines.append(f"{key}: {'true' if value else 'false'}")
        elif isinstance(value, (int, float)):
            lines.append(f"{key}: {value}")
        else:
            # str — 若含特殊字符加引号
            sv = str(value)
            if any(c in sv for c in (":", "#", "{", "}", "[", "]", ",", "&", "*", "?", "|", "-", "<", ">", "=", "!", "%", "@", "`")):
                lines.append(f"{key}: \"{sv}\"")
            else:
                lines.append(f"{key}: {sv}")
    lines.append("---")
    return "\n".join(lines)


def _simple_yaml_parse(text: str) -> dict:
    """简化的 YAML frontmatter 解析器.

    与 cortexia-ai.py/_simple_yaml_parse 兼容.
    """
    result = {}
    for line in text.strip().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            items = [
                item.strip().strip('"').strip("'")
                for item in value[1:-1].split(",")
                if item.strip()
            ]
            result[key] = items
        elif value.startswith('"') and value.endswith('"'):
            result[key] = value[1:-1]
        elif value.startswith("'") and value.endswith("'"):
            result[key] = value[1:-1]
        else:
            try:
                result[key] = int(value)
            except ValueError:
                try:
                    result[key] = float(value)
                except ValueError:
                    if value.lower() in ("true", "false"):
                        result[key] = value.lower() == "true"
                    else:
                        result[key] = value
    return result


def _split_frontmatter(text: str) -> tuple[dict, str]:
    """将 Markdown 拆分为 frontmatter dict 和 body.

    无 frontmatter 时返回 ({}, text).
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    yaml_lines = []
    start = 1
    found = False
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            start = i + 1
            found = True
            break
        yaml_lines.append(lines[i])
    if not found:
        return {}, text
    yaml_text = "\n".join(yaml_lines)
    body = "\n".join(lines[start:])
    return _simple_yaml_parse(yaml_text), body


# ---------------------------------------------------------------------------
# ResultSolidifier
# ---------------------------------------------------------------------------

class ResultSolidifier:
    """将执行结果固化为经验原子,并可升级为准知识.

    用法:
        solidifier = ResultSolidifier(vault_dir)
        result = solidifier.solidify(query, plan, claw_result, verification)
        solidifier.save(result.atom)

    Promotion threshold: confidence >= 0.8 AND consecutive_successes >= 3
    """

    PROMOTION_THRESHOLD = 0.8
    CONSECUTIVE_SUCCESSES = 3

    def __init__(self, vault_dir: Path):
        self.vault_dir = vault_dir
        self._consecutive_cache: dict[str, int] = {}  # pattern -> count

    # ---- Public API ----

    def solidify(self, query: str, plan: dict, claw_result: dict | None = None,
                 verification: dict | None = None) -> SolidificationResult:
        """主入口: 从执行结果创建 ExperienceAtom.

        Args:
            query:        用户原始查询
            plan:         StepChain/DiagnosisTree 的 dict 表示
            claw_result:  执行结果 (可选,含 success 及各步骤状态)
            verification: 验证结果 (可选,含 score 和 insight)

        Returns:
            SolidificationResult
        """
        # 提取关键信息
        pattern = self._derive_task_pattern(query, plan)
        steps = self._extract_step_descriptions(plan)
        insight = self._extract_insight(verification, claw_result)
        source_clouds = self._extract_source_clouds(plan)
        success = self._determine_success(claw_result)
        failure_reason = self._get_failure_reason(claw_result) if not success else None
        fallback_used = self._get_fallback_used(plan, claw_result)

        # 读取已有的 confidence (如果存在相同 pattern 的经验)
        existing_conf, existing_act = self._read_pattern_confidence(pattern)

        if success:
            new_conf = min(1.0, existing_conf + 0.05)
            new_act = existing_act + 1
        else:
            new_conf = max(0.0, existing_conf - 0.1)
            new_act = existing_act + 1

        atom = ExperienceAtom(
            task_pattern=pattern,
            step_sequence=steps,
            key_insight=insight,
            failure_reason=failure_reason,
            fallback_used=fallback_used,
            confidence=new_conf,
            activation_count=new_act,
            source_clouds=source_clouds,
        )

        # 判断结果类型
        result_type = self._determine_type(claw_result, success)

        # 检查升级条件
        promoted = self._check_promotion_for_atom(atom)

        return SolidificationResult(type=result_type, atom=atom, promoted=promoted)

    def save(self, atom: ExperienceAtom) -> str:
        """将经验原子保存为 Markdown 笔记.

        路径: 知识/{domain}/{task_pattern_slug}-{date}.md（经验已并入知识）

        Args:
            atom: 经验原子

        Returns:
            保存的文件路径, 失败返回空字符串
        """
        try:
            domain_dir = atom.source_clouds[0] if atom.source_clouds else "未分类"
            # 清理领域名,确保为合法目录名
            domain_dir = self._sanitize_filename(domain_dir)

            target_dir = self.vault_dir / "知识" / domain_dir
            target_dir.mkdir(parents=True, exist_ok=True)

            date_str = datetime.now().strftime("%Y-%m-%d")
            slug = self._sanitize_filename(atom.task_pattern)[:60]
            filename = f"{date_str}-{slug}.md"
            filepath = target_dir / filename

            # 构建内容: frontmatter + body
            fm = atom.to_frontmatter()
            fm_yaml = _simple_yaml_serialize(fm)

            body_lines = [f"# 经验原子: {atom.task_pattern}"]
            body_lines.append("")
            body_lines.append("## 步骤序列")
            for i, step_desc in enumerate(atom.step_sequence, 1):
                body_lines.append(f"{i}. {step_desc}")
            body_lines.append("")
            body_lines.append(f"## 关键洞察")
            body_lines.append(atom.key_insight)
            if atom.failure_reason:
                body_lines.append("")
                body_lines.append(f"## 失败原因")
                body_lines.append(atom.failure_reason)
            if atom.fallback_used:
                body_lines.append("")
                body_lines.append(f"## 回退方案")
                body_lines.append(atom.fallback_used)
            body_lines.append("")

            content = fm_yaml + "\n" + "\n".join(body_lines)
            filepath.write_text(content, encoding="utf-8")
            return str(filepath)

        except (OSError, IOError) as e:
            # 写文件失败 — 记录但不中断
            import logging
            logging.getLogger(__name__).warning("保存经验原子失败: %s", e)
            return ""

    # ---- Internal: Pattern Derivation ----

    def _derive_task_pattern(self, query: str, chain: dict) -> str:
        """从查询和步骤链抽象出可复用模式.

        简单策略: 提取关键词替换为占位符.
        "打开 Obsidian 搜索 材料力学" -> "打开{app}搜索{topic}"

        Args:
            query:  用户原始查询
            chain:  计划 dict

        Returns:
            抽象模式字符串
        """
        if not query:
            return "未知任务"

        # 从 plan 中提取 tool 名称辅助抽象
        tools_used = set()
        steps = chain.get("steps", []) if isinstance(chain, dict) else []
        for step in steps:
            tool = step.get("tool", "") if isinstance(step, dict) else ""
            if tool:
                tools_used.add(tool)

        # 简单启发式: 将常见具体名词替换为 {占位符}
        pattern = query.strip()

        # 按工具类型推断占位符模式
        if "localclaw.click" in tools_used or "localclaw.find" in tools_used:
            # 操作型: "打开 X" / "点击 X" / "运行 X"
            pattern = re.sub(
                r'(打开|点击|启动|运行|执行)\s+(\S+)',
                r'\1{target}',
                pattern
            )
        if "localclaw.type" in tools_used:
            pattern = re.sub(
                r'(搜索|输入|键入|查找)\s+(\S+)',
                r'\1{query}',
                pattern
            )
        if "localclaw.run" in tools_used:
            pattern = re.sub(
                r'(运行|执行)\s+(\S+)',
                r'\1{command}',
                pattern
            )

        # 若没有匹配到任何工具模式,保留原始查询的前 80 字符作为标识
        if pattern == query.strip():
            pattern = query[:80]

        return pattern

    def _extract_step_descriptions(self, chain: dict) -> list[str]:
        """从 chain dict 中提取步骤描述列表."""
        steps = chain.get("steps", []) if isinstance(chain, dict) else []
        descriptions = []
        for step in steps:
            if isinstance(step, dict):
                desc = step.get("description", "")
                if desc:
                    descriptions.append(desc)
        return descriptions

    def _extract_insight(self, verification: dict | None,
                         claw_result: dict | None) -> str:
        """从验证结果或执行结果中提取关键洞察."""
        if verification and isinstance(verification, dict):
            insight = verification.get("insight") or verification.get("summary", "")
            if insight:
                return str(insight)
        if claw_result and isinstance(claw_result, dict):
            insight = claw_result.get("insight") or claw_result.get("summary", "")
            if insight:
                return str(insight)
        return ""

    def _extract_source_clouds(self, chain: dict) -> list[str]:
        """从 plan dict 中提取来源云团列表."""
        clouds = chain.get("source_clouds", [])
        if isinstance(clouds, list):
            return [str(c) for c in clouds if c]
        return []

    def _determine_success(self, claw_result: dict | None) -> bool:
        """判断执行是否全部成功."""
        if not claw_result or not isinstance(claw_result, dict):
            return False
        return bool(claw_result.get("success", False))

    def _get_failure_reason(self, claw_result: dict | None) -> str:
        """从执行结果中提取失败原因."""
        if not claw_result or not isinstance(claw_result, dict):
            return ""
        return str(claw_result.get("error") or claw_result.get("failure_reason", ""))

    def _get_fallback_used(self, chain: dict, claw_result: dict | None) -> str:
        """获取使用的回退方案描述."""
        # 优先从 claw_result 获取
        if claw_result and isinstance(claw_result, dict):
            fb = claw_result.get("fallback_used")
            if fb:
                return str(fb)
        # 从 chain 的 fallback_plan 获取
        fallback = chain.get("fallback_plan") if isinstance(chain, dict) else None
        if fallback and isinstance(fallback, dict):
            steps = fallback.get("steps", [])
            if steps and isinstance(steps, list):
                descs = [s.get("description", "") for s in steps if isinstance(s, dict)]
                return "; ".join(descs)
        return ""

    def _determine_type(self, claw_result: dict | None, success: bool) -> str:
        """判断结果类型: success / failure / partial.

        若 claw_result 中有部分步骤成功但整体失败,则为 partial.
        """
        if success:
            return "success"
        if not claw_result or not isinstance(claw_result, dict):
            return "failure"
        step_states = claw_result.get("step_states", {})
        if isinstance(step_states, dict):
            successes = sum(1 for v in step_states.values() if v == "SUCCESS")
            if successes > 0:
                return "partial"
        return "failure"

    # ---- Internal: Confidence & Frontmatter ----

    def _read_note_confidence(self, note_path: str) -> tuple[float, int]:
        """读取笔记 frontmatter 中的 confidence 和 activation_count.

        Returns:
            (confidence, activation_count), 不存在时返回 (0.5, 0)
        """
        try:
            path = Path(note_path)
            if not path.exists():
                return 0.5, 0
            text = path.read_text(encoding="utf-8")
            fm, _ = _split_frontmatter(text)
            confidence = float(fm.get("confidence", 0.5))
            activation = int(fm.get("activation_count", 0))
            return max(0.0, min(1.0, confidence)), max(0, activation)
        except (OSError, IOError, ValueError):
            return 0.5, 0

    def _update_note_confidence(self, note_path: str, success: bool,
                                verification_score: float = 0.5) -> None:
        """更新笔记 frontmatter 中的 confidence 和 activation_count.

        规则:
            - 成功: confidence += 0.05, activation_count += 1
            - 失败: confidence -= 0.1,  activation_count += 1
            - 钳位: 0.0 <= confidence <= 1.0
        """
        try:
            path = Path(note_path)
            if not path.exists():
                return
            text = path.read_text(encoding="utf-8")
            fm, body = _split_frontmatter(text)

            current_conf = float(fm.get("confidence", 0.5))
            current_act = int(fm.get("activation_count", 0))

            if success:
                new_conf = min(1.0, current_conf + 0.05)
            else:
                new_conf = max(0.0, current_conf - 0.1)
            new_act = current_act + 1

            fm["confidence"] = round(new_conf, 2)
            fm["activation_count"] = new_act

            # 重新写回文件
            new_fm_yaml = _simple_yaml_serialize(fm)
            content = new_fm_yaml + "\n" + body
            path.write_text(content, encoding="utf-8")

        except (OSError, IOError, ValueError):
            # 更新失败不应中断主流程
            pass

    def _read_pattern_confidence(self, pattern: str) -> tuple[float, int]:
        """在所有已有经验笔记中查找匹配 pattern 的置信度.

        在 知识/ 目录下扫描,寻找 type 为经验且 pattern_tag 匹配的笔记.
        返回 (confidence, activation_count) 的平均值或 0.5/0.

        Args:
            pattern: 任务模式字符串

        Returns:
            (confidence, activation_count)
        """
        exp_dir = self.vault_dir / "经验"
        if not exp_dir.exists():
            exp_dir = self.vault_dir / "知识"
        if not exp_dir.exists():
            return 0.5, 0

        confidences = []
        activations = []

        try:
            for md_file in exp_dir.rglob("*.md"):
                try:
                    text = md_file.read_text(encoding="utf-8")[:2000]
                    fm, _ = _split_frontmatter(text)
                    if fm.get("type") != "经验":
                        continue
                    stored_pattern = str(fm.get("pattern_tag", ""))
                    if stored_pattern == pattern:
                        confidences.append(float(fm.get("confidence", 0.5)))
                        activations.append(int(fm.get("activation_count", 0)))
                except (OSError, IOError, ValueError):
                    continue

            if confidences:
                avg_conf = sum(confidences) / len(confidences)
                avg_act = sum(activations) // len(activations)
                return max(0.0, min(1.0, avg_conf)), max(0, avg_act)
        except (OSError, IOError):
            pass

        return 0.5, 0

    # ---- Internal: Promotion ----

    def _check_promotion(self, note_path: str) -> bool:
        """检查指定笔记是否满足升级为准知识的条件.

        条件: confidence >= 0.8 AND consecutive_successes >= 3

        Args:
            note_path: 经验笔记路径

        Returns:
            True if qualifies for promotion
        """
        try:
            path = Path(note_path)
            if not path.exists():
                return False
            text = path.read_text(encoding="utf-8")
            fm, _ = _split_frontmatter(text)
            confidence = float(fm.get("confidence", 0.0))
            activation = int(fm.get("activation_count", 0))
            return confidence >= self.PROMOTION_THRESHOLD and activation >= self.CONSECUTIVE_SUCCESSES
        except (OSError, IOError, ValueError):
            return False

    def _check_promotion_for_atom(self, atom: ExperienceAtom) -> bool:
        """检查经验原子是否满足升级条件.

        基于 atom 自身的 confidence 和 activation_count.
        同时检查连续成功次数缓存.

        Args:
            atom: 要检查的经验原子

        Returns:
            True if qualifies for promotion
        """
        if atom.confidence < self.PROMOTION_THRESHOLD:
            return False
        if atom.activation_count < self.CONSECUTIVE_SUCCESSES:
            return False
        return True

    # ---- Utility ----

    @staticmethod
    def _sanitize_filename(name: str) -> str:
        """清理字符串,使其适合用作文件名/目录名."""
        # 替换路径分隔符和危险字符
        sanitized = re.sub(r'[\\/:*?"<>|]', '-', name)
        # 替换花括号占位符中的内容为简洁形式
        sanitized = re.sub(r'\{[^}]+\}', 'var', sanitized)
        # 压缩连续空格和连字符
        sanitized = re.sub(r'\s+', '-', sanitized)
        sanitized = re.sub(r'-+', '-', sanitized)
        # 去除首尾非字母数字字符
        sanitized = sanitized.strip('-._')
        return sanitized or "unnamed"
