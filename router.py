#!/usr/bin/env python3
"""router — 确定性输入路由与能力包

不调用 LLM，不做语义猜测。只根据输入形态和显式信号决定 Route：
- 输入形态：normal / shell / command
- 显式信号：寒暄、个人提问、回忆、主题命中、工作区工具请求

输出 RouteDecision 和 CapabilityBundle，供 API 层后续接入。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from cortexia_workspace_tools import (
    EXEC_TOOLKIT,
    MODIFY_TOOLKIT,
    READ_TOOLKIT,
    tool_schemas,
)

VAULT_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


class InputMode(str, Enum):
    NORMAL = "normal"
    SHELL = "shell"
    COMMAND = "command"


class Route(str, Enum):
    SMALLTALK = "smalltalk"
    PROFILE_QUESTION = "profile_question"
    WORKSPACE_TOOL = "workspace_tool"
    KNOWLEDGE_TOPIC = "knowledge_topic"
    RECALL = "recall"
    SHELL = "shell"
    COMMAND = "command"
    DEFAULT_CHAT = "default_chat"


class MemoryPolicy(str, Enum):
    NONE = "none"
    HISTORY_ONLY = "history_only"
    TOPIC = "topic"
    RECALL = "recall"
    PROFILE = "profile"


@dataclass(frozen=True)
class InputEnvelope:
    text: str
    session_id: str = ""
    mode: InputMode = InputMode.NORMAL
    tool_mode: str = "off"
    agent: str = ""
    files: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    mentions: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RouteDecision:
    route: Route
    confidence: float
    reason: str
    topic_hits: tuple[str, ...] = ()
    followup: bool = False
    recall_query: bool = False
    profile_query: bool = False
    smalltalk: bool = False
    # 续接/确认/验证类短句：没有明确执行对象。命中时本回合不给工具，
    # 避免"继续""验证一下"被当成"去改文件、跑命令"。
    conversational: bool = False


@dataclass(frozen=True)
class CapabilityBundle:
    name: str
    system_prompt: str
    allowed_tools: tuple[str, ...]
    memory_policy: MemoryPolicy
    model_tier: str = "fast"
    tool_mode: str = "off"
    inject_user_profile: bool = False
    max_topic_results: int = 3
    toolkits: tuple[str, ...] = ()


@dataclass(frozen=True)
class RoutedRequest:
    decision: RouteDecision
    bundle: CapabilityBundle
    agent: str


# ---------------------------------------------------------------------------
# 显式信号常量
# ---------------------------------------------------------------------------

RECALL_HINTS = ("聊过", "之前", "历史", "记得", "回顾", "讨论过", "上次", "以前", "刚才")

FOLLOWUP_CUES = (
    "它", "这个", "那个", "上面", "刚才", "继续", "还有", "为什么",
    "怎么做", "详细", "展开", "举个例子", "再说", "进一步",
)

# 续接/确认/验证类短句。命中且没有明确执行对象时，本回合只给读取组。
CONVERSATIONAL_CUES = (
    "继续", "接着", "然后呢", "再说", "验证", "确认", "复查", "核对",
    "检查", "再看", "好了吗", "完成了吗", "没问题吧", "对吧", "行吗", "可以吗",
)

# 纯续接词：在任务里就是“接着干”，不能按只读续接处理，否则写/执行工具全被拿掉。
CONTINUATION_CUES = (
    "继续", "接着", "往下", "下一步", "继续做", "继续吧", "continue", "goon",
    # 重试/确认上一步：任务语境下同样是续接，不能拿走写/执行工具
    "再试", "重试", "试试", "再来", "怎么还不", "还是不行", "可以用了",
)

# 出现这些词说明消息里有具体对象或动作，不能按“短句续接”处理。
WORK_OBJECT_CUES = (
    "改", "写", "删", "建", "跑", "执行", "安装", "部署", "查一下", "搜索",
    "搜一下", "打开", "修复", "实现", "目录", "文件", "路径", "仓库", "代码",
    "接口", "测试", "项目", ".py", ".ts", ".js", ".md", "/", "\\", "`",
)

PROFILE_HINTS = (
    "我是什么样的人",
    "我是谁",
    "你了解我",
    "对我的了解",
    "谈谈我",
    "我的性格",
    "我的特点",
    "我的画像",
)

SMALLTALK_WORDS = {
    "你好", "您好", "hi", "hello", "hey", "在吗", "在么", "早", "早上好",
    "中午好", "下午好", "晚上好", "晚安", "谢谢", "多谢", "感谢", "好的",
    "好", "嗯", "哦", "ok", "okay", "可以", "收到", "再见", "拜拜", "bye",
    "哈喽", "嗨",
}

TOPIC_STOPWORDS = {
    "经验", "想法", "知识", "创新", "画像", "系统", "数据", "方法", "问题",
    "内容", "信息", "项目", "技术", "设计", "分析", "管理", "工具", "模型",
    "学习", "工作", "生活", "时间", "用户", "助手", "笔记", "文档", "总结",
    "记录", "流程", "结构", "功能", "需求", "目标", "方案", "结果", "状态",
    "配置", "文件", "代码", "接口", "服务", "平台", "应用", "场景", "能力",
    "效果", "价值", "方式", "过程", "部分", "相关", "主要", "核心", "基础",
    "常见", "简单", "复杂", "优化", "实现", "使用", "开发", "测试", "部署",
    "安装", "设置", "选择", "比较", "介绍", "解释", "理解", "掌握", "提高",
    "解决", "处理", "支持", "包括", "通过", "进行", "一个", "这个", "那个",
    "可以", "需要", "如何",
}

_TOPIC_INDEX_CACHE: tuple[str, ...] | None = None
_TOPIC_INDEX_AT = 0.0


# ---------------------------------------------------------------------------
# 显式信号判断
# ---------------------------------------------------------------------------


def is_smalltalk(message: str) -> bool:
    text = re.sub(
        r"[\s!！。,.，?？~～、:：;；\"'“”‘’()（）\[\]【】]+",
        "",
        message.strip().lower(),
    )
    if not text:
        return True
    if text in SMALLTALK_WORDS:
        return True
    # 问候语后面跟了实质内容（"你好，帮我看看…"）不算寒暄，否则会被压成一句"你好"
    for word in ("你好", "您好", "哈喽", "嗨嗨"):
        if text.startswith(word):
            return len(text) <= len(word) + 2
    return False


def is_profile_query(message: str) -> bool:
    if any(hint in message for hint in PROFILE_HINTS):
        return True
    return "我" in message and any(
        key in message
        for key in ("性格", "特点", "偏好", "习惯", "了解", "记得我", "什么样的人")
    )


def topic_index() -> tuple[str, ...]:
    """链首 + 笔记概念/标签构成的轻量主题索引。"""
    global _TOPIC_INDEX_CACHE, _TOPIC_INDEX_AT
    now = time.time()
    if _TOPIC_INDEX_CACHE is not None and now - _TOPIC_INDEX_AT < 300:
        return _TOPIC_INDEX_CACHE

    terms: set[str] = set()
    try:
        from cortexia_chain import ChainGraph
        for head in ChainGraph().heads.values():
            if head.keyword.strip():
                terms.add(head.keyword.strip())
    except Exception:
        pass

    try:
        abstracts = json.loads(
            (VAULT_DIR / ".cortexia" / "note_abstracts.json").read_text(
                encoding="utf-8"
            )
        )
        for value in abstracts.values():
            if not isinstance(value, dict):
                continue
            for concept in (value.get("concepts") or []) + (value.get("tags") or []):
                text = str(concept).strip()
                if len(text) >= 2 and text not in TOPIC_STOPWORDS:
                    terms.add(text)
    except Exception:
        pass

    _TOPIC_INDEX_CACHE = tuple(sorted(terms, key=len, reverse=True))
    _TOPIC_INDEX_AT = now
    return _TOPIC_INDEX_CACHE


def topic_hits(message: str, limit: int = 8) -> list[str]:
    text = message.lower()
    hits: list[str] = []
    for term in topic_index():
        if term.lower() in text:
            hits.append(term)
            if len(hits) >= limit:
                break
    return hits


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------


_LLM_ROUTE_SYSTEM = """你是 Cortexia 的消息路由器。判断用户这条消息该走哪条路由。只输出 JSON：

{"route": "smalltalk|profile_question|recall|knowledge_topic|default_chat", "conversational": false, "explicit_topic": false, "memory_probe": false, "confidence": 0.0~1.0, "reason": "一句话"}

路由含义：
- smalltalk：纯寒暄、打招呼、道谢、告别，没有实质内容
- profile_question：在问"我是什么样的人/你了解我什么/我的性格偏好"
- recall：在问"我们之前聊过什么/你还记得/上次讨论的"
- knowledge_topic：在问某个具体知识或项目话题（技术、学习、生活主题等）
- default_chat：其他普通聊天/问题

conversational：这条消息是不是"续接/确认/验证"类短句，本身没有明确的执行对象。
- "继续" / "然后呢" / "继续验证" / "确认一下" / "再看看" / "好了吗" → true
- "再试一下" / "现在可以用了，再试一下" / "还是不行，再试试" → false（重试上一步操作，必须有工具）
- "验证一下 cortexia_insights.py 能不能导入" / "继续改 README" / "查一下 X" / "跑一下测试" → false（有对象或动作）
- "你忘了？" / "我们之前聊过什么" → false（回忆类，交给路由和记忆层）
- "我已经导入了呀，为什么你看不到" / "现在还在跑吗" / "你确定？" / "再看一下库" → false（要求核对实际状态，必须查工具）

explicit_topic：用户是否主动把情绪、情感、心理、关系困扰当话题。
- "我最近很焦虑" / "又想起前女友" → true
- "焦虑的生理机制是什么" / "今天好累" → false（知识问题或普通状态）

memory_probe：用户是否指出助手忘记/遗漏，或要求回忆之前说过的事。
- "你忘了，我之前说过我吃鱼油" / "我不是说过吗" → true
- "我们之前聊过什么" / "我忘了带钥匙" → false

规则：
- 问候语后面跟着实质内容（"你好，聊聊 transformer"）不要算 smalltalk，按实际内容走。
- 拿不准时 conversational 输出 false，route 用 default_chat。
- 拿不准时 explicit_topic 和 memory_probe 都输出 false。
- 只输出 JSON，不要解释。"""


def _truthy(value) -> bool:
    return value is True or str(value).strip().lower() in ("1", "true", "yes")


def _is_conversational(text: str) -> bool:
    """确定性兜底：短句、只有续接/确认词、没有可执行对象。"""
    compact = re.sub(r"[\s。！？!?…，,、；;：:]+", "", text or "")
    if not compact or len(compact) > 24:
        return False
    if not any(cue in compact for cue in CONVERSATIONAL_CUES):
        return False
    lowered = compact.lower()
    if any(obj in lowered for obj in WORK_OBJECT_CUES):
        return False
    return True


def _is_continuation(text: str) -> bool:
    """纯继续指令（“继续”“接着做”）：任务语境下应当放行写/执行工具。"""
    compact = re.sub(r"[\s。！？!?…，,、；;：:、]+", "", (text or "").lower())
    if not compact or len(compact) > 20:
        return False
    if any(obj in compact for obj in WORK_OBJECT_CUES):
        return False
    return any(cue in compact for cue in CONTINUATION_CUES)

_LLM_ROUTE_MAP = {
    "smalltalk": Route.SMALLTALK,
    "profile_question": Route.PROFILE_QUESTION,
    "recall": Route.RECALL,
    "knowledge_topic": Route.KNOWLEDGE_TOPIC,
    "default_chat": Route.DEFAULT_CHAT,
}


def route_llm(envelope: InputEnvelope) -> RouteDecision | None:
    """用 LLM 判断路由。失败/未启用返回 None，由调用方退回 route_explicit。"""
    if envelope.mode != InputMode.NORMAL:
        return None
    text = (envelope.text or "").strip()
    if not text:
        return None
    try:
        import cortexia_llm_ops as llm_ops

        if not llm_ops.enabled():
            return None
        data = llm_ops.call_operation_json("router.route", _LLM_ROUTE_SYSTEM, text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    # 路由提示词顺带问了闸门的两个布尔值，写回闸门缓存，省掉每轮一次 LLM
    try:
        import cortexia_query_gate as _gate

        _gate.remember(text, data)
    except Exception:
        pass

    route = _LLM_ROUTE_MAP.get(str(data.get("route", "")).strip().lower())
    if route is None:
        return None

    try:
        confidence = float(data.get("confidence", 0.7))
    except (TypeError, ValueError):
        confidence = 0.7
    confidence = max(0.0, min(1.0, confidence))

    topic = tuple(topic_hits(text))
    followup = any(cue in text for cue in FOLLOWUP_CUES)
    recall = route == Route.RECALL
    profile = route == Route.PROFILE_QUESTION
    smalltalk = route == Route.SMALLTALK
    # 普通聊天和知识话题可以“无工具续接”：这两类通常只需基于上下文回答。
    # 回忆/画像可能需要检索工具，不在这里一刀切。
    conversational = _truthy(data.get("conversational")) and route in (
        Route.DEFAULT_CHAT, Route.KNOWLEDGE_TOPIC)

    # 寒暄但带主题命中时，别让"你好，聊聊 X"被压成一句问候
    if smalltalk and (topic or recall):
        route = Route.KNOWLEDGE_TOPIC if topic else Route.RECALL
        smalltalk = False

    # LLM 容易把"今天好累"这类短句误判成纯寒暄。寒暄路由不注入任何记忆，
    # 归还给确定性判断：只有确实像寒暄才走 smalltalk，否则用 default_chat。
    if smalltalk and not is_smalltalk(text):
        route = Route.DEFAULT_CHAT
        smalltalk = False

    return RouteDecision(
        route=route,
        confidence=confidence,
        reason=f"llm: {str(data.get('reason', ''))[:80]}",
        topic_hits=topic,
        followup=followup,
        recall_query=recall,
        profile_query=profile,
        smalltalk=smalltalk,
        conversational=conversational,
    )


def route_explicit(envelope: InputEnvelope) -> RouteDecision:
    """按显式信号给出路由，不调用模型。"""
    text = (envelope.text or "").strip()
    followup = any(cue in text for cue in FOLLOWUP_CUES)
    topic = tuple(topic_hits(text))
    recall = any(hint in text for hint in RECALL_HINTS)
    profile = is_profile_query(text)
    smalltalk = is_smalltalk(text)

    def decision(
        route: Route,
        confidence: float,
        reason: str,
        **kwargs: Any,
    ) -> RouteDecision:
        return RouteDecision(
            route=route,
            confidence=confidence,
            reason=reason,
            topic_hits=topic,
            followup=followup,
            recall_query=recall,
            profile_query=profile,
            smalltalk=smalltalk,
            conversational=(route in (Route.DEFAULT_CHAT, Route.KNOWLEDGE_TOPIC)
                            and _is_conversational(text)),
            **kwargs,
        )

    if envelope.mode == InputMode.SHELL:
        return decision(Route.SHELL, 1.0, "explicit shell mode")
    if envelope.mode == InputMode.COMMAND:
        return decision(Route.COMMAND, 1.0, "explicit command mode")

    # 寒暄只认"纯寒暄"：带实质内容或带主题命中的消息一律往下走，
    # 否则"你好，聊聊 transformer"会被当成问候吞掉
    if smalltalk and not topic and not recall:
        return decision(Route.SMALLTALK, 0.95, "smalltalk")
    if profile:
        return decision(Route.PROFILE_QUESTION, 0.9, "profile question")
    if recall:
        return decision(Route.RECALL, 0.85, "recall hint")
    if topic:
        return decision(Route.KNOWLEDGE_TOPIC, 0.8, "topic hit")
    return decision(Route.DEFAULT_CHAT, 0.5, "no explicit route")


# ---------------------------------------------------------------------------
# 能力包
# ---------------------------------------------------------------------------

BASE_PROMPT = (
    "你是 Cortexia（助手），用户是用户本人。"
    "用户说“我”时指用户本人，不是助手。"
    "回答保持技术优先、简洁，避免使用星号（*）格式。"
    "如果系统提供了对话历史或链尾记忆，基于这些内容回答，不要声称无法访问。"
)

CHAT_PROMPT = BASE_PROMPT + "基于系统提供的上下文回答，不要编造未提供的内容。"

CONVERSATIONAL_PROMPT = (
    "这条消息是续接/确认/验证类短句。先基于已有上下文回答；"
    "需要核对实际状态（进程在不在、数据有没有、文件改没改）时可以调用只读工具查询，"
    "不要做修改或执行。如果对象或动作不明确，直接问一句，不要猜。"
)

SMALLTALK_PROMPT = (
    BASE_PROMPT
    + "这是普通问候或寒暄。简短回应，不要罗列用户资料、项目或知识笔记。"
)

PROFILE_PROMPT = (
    BASE_PROMPT
    + "用户正在询问关于用户本人的情况。基于用户信息描述用户，"
    "不要描述助手自己，也不要把助手的设定当成用户。"
)

KNOWLEDGE_PROMPT = (
    BASE_PROMPT
    + "基于命中的链尾和知识笔记回答，不要编造未命中的内容。"
    "如果用户问聊过什么，基于提供的对话历史和链尾记忆回答，不要声称无法访问。"
)

WORKSPACE_PROMPT = (
    BASE_PROMPT
    + "你只能使用本轮提供的工作区工具。基于工具执行的实际结果回答；"
    "工具失败或用户拒绝要如实说明，不要声称执行了没有成功完成的操作。"
)


TOOLKIT_TOOLS = {
    "read": READ_TOOLKIT,
    "modify": MODIFY_TOOLKIT,
    "exec": EXEC_TOOLKIT,
}


def _toolkits_for(route: Route, tool_mode: str,
                  conversational: bool = False) -> tuple[str, ...]:
    """按路由和工具模式挑选工具组。

    工具放权：只要 tool_mode 不是 off，就把工具交给模型自己决定用哪个。
    - readonly：只给读取组
    - ask / auto：读取组 + 修改组 + 执行组（写操作由权限层弹窗确认）
    - 寒暄不给工具：问候语带上工具只会诱发无意义的目录浏览
    - 续接/确认类短句只给读取组：这类消息常在核对上一轮结论（"为什么看不到"），
      没有只读工具模型就只能凭旧上下文猜；写和执行仍然不给，避免误改。
    """
    if tool_mode == "off" or route == Route.SMALLTALK:
        return ()
    if tool_mode == "readonly" or conversational:
        return ("read",)
    return ("read", "modify", "exec")


def _tools_for_toolkits(toolkits: tuple[str, ...]) -> tuple[str, ...]:
    tools: list[str] = []
    for name in toolkits:
        for tool in TOOLKIT_TOOLS.get(name, ()):
            if tool not in tools:
                tools.append(tool)
    return tuple(tools)


def capability_for(
    route: Route,
    tool_mode: str = "off",
    action: str = "",
    conversational: bool = False,
    continuation: bool = False,
) -> CapabilityBundle:
    """把 Route 映射到能力包。

    action 参数保留只为兼容旧调用方，不再参与工具选择：工具由 tool_mode 决定，
    模型通过原生 Function Calling 自己决定调哪个。
    conversational 命中时本回合只给读取组；但纯“继续/接着”属于执行续接，
    continuation=True 时恢复完整工具组，否则任务会卡在“没有写工具”。
    """
    mode = tool_mode if tool_mode in ("off", "readonly", "ask", "auto", "trust") else "off"
    downgrade = conversational and not continuation
    toolkits = _toolkits_for(route, mode, downgrade)
    tools = _tools_for_toolkits(toolkits)
    suffix = ("\n\n" + CONVERSATIONAL_PROMPT) if downgrade else ""
    # fast 档（xunfei / local-lumen）工具调用能力弱，带工具时升到 capable
    tier = "capable" if tools else "fast"

    if route in (Route.WORKSPACE_TOOL, Route.SHELL, Route.COMMAND):
        return CapabilityBundle(
            name="workspace",
            system_prompt=WORKSPACE_PROMPT + suffix,
            allowed_tools=tools,
            memory_policy=MemoryPolicy.HISTORY_ONLY,
            model_tier=tier,
            tool_mode=mode,
            toolkits=toolkits,
        )

    if route == Route.PROFILE_QUESTION:
        return CapabilityBundle(
            name="chat",
            system_prompt=PROFILE_PROMPT + suffix,
            allowed_tools=tools,
            memory_policy=MemoryPolicy.PROFILE,
            model_tier=tier,
            inject_user_profile=True,
            tool_mode=mode,
            toolkits=toolkits,
        )

    if route == Route.KNOWLEDGE_TOPIC:
        return CapabilityBundle(
            name="knowledge",
            system_prompt=KNOWLEDGE_PROMPT + suffix,
            allowed_tools=tools,
            memory_policy=MemoryPolicy.TOPIC,
            model_tier="capable",
            tool_mode=mode,
            toolkits=toolkits,
        )

    if route == Route.RECALL:
        return CapabilityBundle(
            name="knowledge",
            system_prompt=KNOWLEDGE_PROMPT + suffix,
            allowed_tools=tools,
            memory_policy=MemoryPolicy.RECALL,
            model_tier="capable",
            tool_mode=mode,
            toolkits=toolkits,
        )

    if route == Route.SMALLTALK:
        return CapabilityBundle(
            name="chat",
            system_prompt=SMALLTALK_PROMPT + suffix,
            allowed_tools=(),
            memory_policy=MemoryPolicy.NONE,
            model_tier=tier,
        )

    return CapabilityBundle(
        name="chat",
        system_prompt=CHAT_PROMPT + suffix,
        allowed_tools=tools,
        memory_policy=MemoryPolicy.HISTORY_ONLY,
        model_tier=tier,
        tool_mode=mode,
        toolkits=toolkits,
    )



def tools_for_bundle(bundle: CapabilityBundle) -> list[dict]:
    """把能力包允许的工具转成模型 Function Calling 的 JSON Schema 列表。"""
    return tool_schemas(bundle.allowed_tools)


# ---------------------------------------------------------------------------
# 总入口
# ---------------------------------------------------------------------------


def resolve_agent(
    envelope: InputEnvelope,
    session_agent: str = "",
    bundle: CapabilityBundle | None = None,
) -> str:
    if envelope.agent:
        return envelope.agent
    if session_agent:
        return session_agent
    return bundle.name if bundle else "chat"


def route_request(envelope: InputEnvelope, session_agent: str = "",
                  task_active: bool = False) -> RoutedRequest:
    """task_active 表示本轮之前会话已经进入干活状态（上轮有写/执行工具），
    此时任何短句都按续接处理，不因措辞被降级成只读。"""
    decision = None
    try:
        decision = route_llm(envelope)
    except Exception:
        decision = None
    if decision is None:
        decision = route_explicit(envelope)
    bundle = capability_for(decision.route, envelope.tool_mode,
                            conversational=decision.conversational,
                            continuation=_is_continuation(envelope.text) or task_active)
    return RoutedRequest(
        decision=decision,
        bundle=bundle,
        agent=resolve_agent(envelope, session_agent, bundle),
    )
