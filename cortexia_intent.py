#!/usr/bin/env python3
"""cortexia-intent — 意图理解引擎

将用户的自然语言输入解析为结构化意图（Intent），判断用户是需要
信息回答（query）还是需要执行操作（action）。

两种模式：
1. 关键词快速匹配（低开销，高确定性场景）
2. LLM 深度解析（模糊/复杂场景）

用法：
    from cortexia_intent import parse_intent
    intent = parse_intent("看看这个目录是不是 git 仓库")
    # Intent(task_type="action", action="check", target=".", ...)
"""

import re
from dataclasses import dataclass, field, asdict
from typing import Optional

# ---------------------------------------------------------------------------
# Intent 数据结构
# ---------------------------------------------------------------------------

TASK_TYPES = (
    "query",        # 询问信息（"什么是Git？"）
    "action",       # 要求执行操作（"检查这个目录"）
    "analysis",     # 要求分析（"分析这个项目的结构"）
    "modification", # 要求修改（"帮我改一下这个文件"）
    "creation",     # 要求创建（"新建一个文件"）
    "chat",         # 闲聊/打招呼
)

ACTIONS = (
    "check",    # 检查状态、是否存在
    "list",     # 列出文件/内容
    "read",     # 读取文件
    "search",   # 搜索文件/内容
    "execute",  # 执行命令
    "create",   # 新建
    "edit",     # 修改
    "delete",   # 删除
    "analyze",  # 分析
    "process",  # 处理（ingest等）
    "academic", # 学术搜索
    "graph",    # 知识图谱操作
    "cloud",    # 链图操作（重建/查看，沿用旧动作名）
    "ingest",   # 论文摄入
    "novelty",  # 新颖性检测
    "unknown",  # 未识别
)

# 运用模式：知识被用来的方式
USAGE_MODES = (
    "",              # 未指定（默认：直接回答）
    "step_chain",    # 操作型步骤链（"怎么部署FastAPI"）
    "troubleshoot",  # 诊断型排查树（"git push被拒了"）
    "compare",       # 对比型条件矩阵（"Django还是FastAPI"）
    "cross_domain",  # 创造型跨领域组合（"设计团队知识系统"）
    "feasibility",   # 可行性评估
    "analysis",      # 量化分析
)


@dataclass
class Intent:
    """用户意图的结构化表示。"""
    task_type: str = "query"           # TASK_TYPES 之一
    action: str = "unknown"            # ACTIONS 之一
    target: str = ""                   # 操作目标（文件路径、目录路径、话题）
    params: dict = field(default_factory=dict)  # 额外参数
    needs_tools: bool = False          # 是否需要工具调用
    confidence: float = 0.0            # 理解置信度 0-1
    raw_text: str = ""                 # 原始输入文本
    usage_mode: str = ""               # 运用模式：step_chain/troubleshoot/compare/cross_domain
    problem_type: str = ""             # 脑-手闭环问题类型：fact/operation/diagnosis/decision/creation

    def get_problem_type(self) -> str:
        """从 usage_mode 映射到脑-手闭环问题类型。"""
        if self.problem_type:
            return self.problem_type
        MAPPING = {
            "step_chain": "operation",
            "troubleshoot": "diagnosis",
            "compare": "decision",
            "cross_domain": "creation",
            "feasibility": "decision",
            "analysis": "fact",
        }
        return MAPPING.get(self.usage_mode, "fact")

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# 关键词模式匹配（快速路径）
# ---------------------------------------------------------------------------

# 行动类关键词 → (task_type, action, 是否需工具)
# 优先级：具体操作（处理/修改/创建）> 搜索 > 检查
# 纯查询关键词（不需要工具）
_QUERY_PATTERNS = [
    r"(什么是|什么是|什么叫|怎么理解|如何理解|解释一下)",
    r"(为什么|为啥|为什么是|怎么来的|原理是什么)",
    r"(区别|区别是什么|有什么不同|vs|versus)",
    r"(教我|怎么用|如何使用|怎样|如何)",
    r"(讲一讲|说说|介绍一下|概述|描述一下)",
    r"(最佳实践|建议|推荐|经验)",
    r"(是什么|是啥|是什么意思|是什么东西)",
    r"(聊一聊|聊聊|谈谈|谈一谈|讲讲|讲一下)",
    r"(了解|了解下|了解一下)\s*(.+?)$",
    r"(？|\?)$",
    # 扩展查询模式：降低 LLM 误判为 search/action 的概率
    r"(.+)(里讲了什么|是做什么的|有什么用|怎么用|如何使用)",
    r"(.+)(可以|能不能|能否|能用来)(.+)(吗|吧|呢)",
    r"(需不需要|要不要|有没有)(.+?)(资源|文档|功能|方法|方案|经验|教程)",
    r"^(.+[^\?]?)(吗|呢|呀|啊|吧)([？?]?\s*)$",
]

# 闲聊关键词（不需要工具，也不需要知识检索）
_CHAT_PATTERNS = [
    r"^(你好|嗨|hi|hello|hey|早上好|下午好|晚上好|早|好久不见)",
    r"^(再见|拜拜|bye|回头见|明天见)",
    r"^(谢谢|多谢|感谢|辛苦了|谢谢您)",
    r"^(在吗|还在吗|有人吗)",
]

# 运用模式关键词 → usage_mode
# 在纯查询模式命中后补充 usage_mode，不影响 intent 分类
_USAGE_MODE_PATTERNS = [
    (r"(怎么|如何|怎样)\s*(安装|部署|配置|使用|实现|搭建|运行|设置|编写|创建)", "step_chain"),
    (r"(怎么|如何|怎样)\s*(解决|修复|恢复|处理|排查|调试|搞定)", "troubleshoot"),
    (r"(报错|失败|被拒|拒绝|不行了|出错了|异常|错误|bug|卡住了|不工作)", "troubleshoot"),
    (r"(还是|vs|versus|对比|比较|区别|哪个好|选哪个|怎么选|优缺点)", "compare"),
    (r"(设计|规划|架构|搭建|构建|创建|建设)\s*(.*)(系统|方案|体系|平台|框架|流程|架构)", "cross_domain"),
    (r"(跨.*域|融合|组合|结合|创新|综合)(.*)(方案|设计|思路|系统)", "cross_domain"),
    # 可行性：XX 可以/能 用来做 YY 吗？
    (r"(可以|能不能|能否|能用来|适用于|适合)\s*(.*)(吗|？|\?)", "feasibility"),
    (r"(增强|优化|改进|提升|应用|集成|整合|采用)\s*(.*)(是否|能不能|可以|可行)", "feasibility"),
    (r"(可行性|是否可行|行不行|能行吗|有效吗|有用吗)", "feasibility"),
    # 量化分析：评估/分析 XX 的成本/收益/效果
    (r"(评估|分析|衡量|测算|量化)(.*)(成本|收益|效果|影响|ROI|投入|产出|时间|数据)", "analysis"),
    (r"(收益|成本|投入|产出|ROI|性价比)(.*)(分析|评估|对比|怎么样)", "analysis"),
]


def _detect_usage_mode(text: str) -> str:
    """检测查询的运用模式。"""
    text_lower = text.lower().strip()
    for pattern, mode in _USAGE_MODE_PATTERNS:
        if re.search(pattern, text_lower):
            return mode
    return ""


def _keyword_match(text: str) -> Optional[Intent]:
    """关键词快速匹配。命中高置信度模式时直接返回 Intent。

    只检测纯查询和闲聊模式；行动类（读文件、改代码、跑命令）不再靠关键词，
    由模型通过 Function Calling 自己决定。
    """
    text_lower = text.lower().strip()

    # 先试纯查询模式（避免 "什么是Git" 被当成执行请求）
    for pattern in _QUERY_PATTERNS:
        if re.search(pattern, text_lower):
            return Intent(
                task_type="query",
                action="unknown",
                target=text[:50],
                needs_tools=False,
                confidence=0.75,
                raw_text=text,
                usage_mode=_detect_usage_mode(text),
            )

    # 再试闲聊模式
    for pattern in _CHAT_PATTERNS:
        if re.search(pattern, text_lower):
            return Intent(
                task_type="chat",
                action="unknown",
                needs_tools=False,
                confidence=0.85,
                raw_text=text,
            )

    # 行动类不再做关键词匹配：工具调用交给模型原生 Function Calling 决定
    return None


# ---------------------------------------------------------------------------
# LLM 深度解析（慢速路径）
# ---------------------------------------------------------------------------

_INTENT_ANALYSIS_PROMPT = """你是一个意图分析器。判断用户消息属于哪一类，输出 JSON（只输出 JSON）。

任务类型：
- "query": 询问知识/概念/信息，只需回答（如"什么是Git？""遗传算法可以增强Cortexia吗"）
- "action": 要求执行操作，需要调用工具（如"检查这个目录""处理待处理文件"）
- "analysis": 要求分析/评估已有内容，可能需要工具读取（如"分析这个项目"）
- "modification": 要求修改现有文件（如"帮我改一下cortexia-ai.py"）
- "creation": 要求创建新文件（如"新建一个README"）
- "chat": 闲聊、打招呼、情感表达

核心原则：
- 只要用户是在"问问题"（问知识、问原理、问方法、问能不能），
  哪怕问题里包含"检查""搜索""分析"等动词，也要归为 "query" 而非 "action"。
- 用户明确说"执行""帮我做""处理"时才归为 action。
- 如果消息含有明确的操作动词（执行、处理、检查、搜索、修改、创建等），
  但目标不明确（如"帮我执行个任务""处理一个东西"），仍归为 action，
  同时 confidence 设 ≤ 0.65 反映目标模糊度。
- 不要因为目标不明确就把 action 降级为 query——分类看动词，置信度看目标。

置信度校准规则（重要）：
- confidence 不仅要反映"是不是 action"，还要反映"目标是否明确"。
- 如果 target 为空、或只有泛泛的词语（如"任务""东西""文件""这个""那里""信息"），
  说明用户没说明具体做什么，confidence 不应超过 0.65。
- 仅当 target 明确指定了对象（文件名、目录名、具体话题等）时，confidence 才可 ≥ 0.8。
- 示例：
  "帮我执行个任务" → target="" 或 target="任务" → confidence ≤ 0.65
  "帮我处理待处理文件" → target="待处理文件" → confidence ≥ 0.85
  "检查这个目录" → target="这个目录" → confidence 0.75~0.85

输出格式：
{
  "task_type": "query|action|analysis|modification|creation|chat",
  "action": "check|list|read|search|execute|create|edit|delete|analyze|process|unknown",
  "target": "操作目标（文件路径、话题等）",
  "needs_tools": true/false,
  "confidence": 0.0~1.0,
  "usage_mode": "step_chain|troubleshoot|compare|cross_domain|空字符串",
  "problem_type": "fact|operation|diagnosis|decision|creation",
  "reason": "简短判断理由"
}

usage_mode 判断依据：
- 用户问"怎么/如何 部署/安装/使用/实现 XX" → "step_chain"
- 用户问"XX报错/失败/被拒/卡住了" → "troubleshoot"
- 用户问"XX还是XX/区别/对比/哪个好" → "compare"
- 用户问"设计/规划/架构 跨领域 XX 系统/方案" → "cross_domain"
- 其他纯知识问题 → 空字符串

problem_type 与 usage_mode 的映射：
- usage_mode == "step_chain" → problem_type = "operation"
- usage_mode == "troubleshoot" → problem_type = "diagnosis"
- usage_mode == "compare" → problem_type = "decision"
- usage_mode == "cross_domain" → problem_type = "creation"
- usage_mode == "" → problem_type = "fact"（默认）
如果不确定 problem_type，设为 "fact"。

用户消息："""


def _llm_parse(text: str, call_llm_fn=None) -> Intent:
    """用 LLM 解析用户意图。需要传入 call_llm_fn(text) 函数。"""
    if call_llm_fn is None:
        # 降级：返回一个保守的 Intent
        return Intent(
            task_type="query",
            confidence=0.3,
            raw_text=text,
        )

    try:
        result = call_llm_fn(_INTENT_ANALYSIS_PROMPT + text)
        if not result:
            return Intent(task_type="query", confidence=0.3, raw_text=text)

        # 清理可能的 markdown 包裹
        result = result.strip()
        if result.startswith("```"):
            lines = result.split("\n", 1)
            result = lines[1] if len(lines) > 1 else result
            result = result.rsplit("\n```", 1)[0] if "\n```" in result else result

        import json
        data = json.loads(result)
        # LLM 可能没输出 usage_mode，用关键词检测兜底
        um = data.get("usage_mode", "") or ""
        if not um:
            um = _detect_usage_mode(text)
        return Intent(
            task_type=data.get("task_type", "query"),
            action=data.get("action", "unknown"),
            target=data.get("target", ""),
            needs_tools=data.get("needs_tools", False),
            confidence=data.get("confidence", 0.5),
            raw_text=text,
            usage_mode=um,
            problem_type=data.get("problem_type", ""),
        )
    except Exception:
        return Intent(task_type="query", confidence=0.3, raw_text=text, usage_mode=_detect_usage_mode(text))


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def parse_intent(text: str, call_llm_fn=None) -> Intent:
    """将用户输入解析为结构化意图。

    先用 LLM 做深度解析（更稳定、更灵活），LLM 不可用或低置信度时退回关键词匹配。

    Args:
        text: 用户原始输入
        call_llm_fn: 可选的 LLM 调用函数，用于深度解析。
                      函数签名: call_llm_fn(user_text) -> str (JSON)

    Returns:
        Intent 对象
    """
    if not text or not text.strip():
        return Intent(task_type="chat", confidence=1.0, raw_text=text or "")

    # 1. LLM 深度路径（优先）
    fn = call_llm_fn
    if fn is None:
        try:
            import cortexia_llm_ops as llm_ops

            if llm_ops.enabled():
                fn = lambda p: llm_ops.call_operation(  # noqa: E731
                    "intent.parse", "你只输出 JSON，不回答任何其他问题。", p
                )
        except Exception:
            fn = None
    if fn is not None:
        llm_intent = _llm_parse(text, fn)
        if llm_intent.confidence >= 0.5:
            return llm_intent

    # 2. 关键词兜底
    intent = _keyword_match(text)
    if intent:
        return intent

    # 3. 都不确定 → 保守返回 query
    return Intent(
        task_type="query",
        confidence=0.3,
        raw_text=text,
    )


def needs_tool_execution(intent: Intent) -> bool:
    """判断意图是否需要在对话中执行工具。

    结合 needs_tools 和 confidence 做最终判断。
    高置信度的 action/analysis/modification/creation → 需要工具。
    """
    if intent.task_type in ("chat",):
        return False
    if intent.task_type == "query" and intent.action in ("unknown",):
        return False
    if intent.confidence < 0.4:
        return False
    return intent.needs_tools
