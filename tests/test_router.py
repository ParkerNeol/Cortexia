#!/usr/bin/env python3
"""test_router.py — 确定性路由与能力包测试

不依赖真实链图、不调用 LLM。主题索引用固定词表注入。

运行:
    python tests/test_router.py
"""

import sys
import time
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import router
from router import (
    CapabilityBundle,
    tools_for_bundle,
    InputEnvelope,
    InputMode,
    MemoryPolicy,
    Route,
    capability_for,
    is_profile_query,
    is_smalltalk,
    route_explicit,
    route_request,
    topic_hits,
)


def set_topics(terms: tuple[str, ...]) -> None:
    router._TOPIC_INDEX_CACHE = terms
    router._TOPIC_INDEX_AT = time.time()


def reset_topics() -> None:
    router._TOPIC_INDEX_CACHE = None
    router._TOPIC_INDEX_AT = 0.0


def test_signals():
    assert is_smalltalk("你好")
    assert is_smalltalk("谢谢")
    assert is_smalltalk("hi")
    assert not is_smalltalk("你好，我想了解 MQTT")

    assert is_profile_query("我是什么样的人")
    assert is_profile_query("谈谈你对我的了解")
    assert not is_profile_query("MQTT 是什么")

    set_topics(("MQTT", "ESP32"))
    assert topic_hits("MQTT 和 ESP32 怎么配合") == ["MQTT", "ESP32"]
    print("  [OK] explicit signals")


def test_routes():
    set_topics(("MQTT", "ESP32"))

    routed = route_request(InputEnvelope(text="你好"))
    assert routed.decision.route == Route.SMALLTALK
    assert routed.decision.smalltalk
    assert routed.bundle.memory_policy == MemoryPolicy.NONE
    assert routed.bundle.allowed_tools == ()

    routed = route_request(InputEnvelope(text="我是什么样的人"))
    assert routed.decision.route == Route.PROFILE_QUESTION
    assert routed.decision.profile_query
    assert routed.bundle.inject_user_profile is True

    routed = route_request(InputEnvelope(text="MQTT 有什么特点"))
    assert routed.decision.route == Route.KNOWLEDGE_TOPIC
    assert "MQTT" in routed.decision.topic_hits
    assert routed.bundle.memory_policy == MemoryPolicy.TOPIC

    routed = route_request(InputEnvelope(text="我们之前聊过什么"))
    assert routed.decision.route == Route.RECALL
    assert routed.decision.recall_query

    routed = route_request(InputEnvelope(text="今天天气怎么样"))
    assert routed.decision.route == Route.DEFAULT_CHAT
    assert routed.bundle.memory_policy == MemoryPolicy.HISTORY_ONLY

    routed = route_request(InputEnvelope(text="它有什么优点"))
    assert routed.decision.route == Route.DEFAULT_CHAT
    assert routed.decision.followup

    print("  [OK] route decisions")


def test_workspace_routes():
    # 工具放权：自然语言不再被关键词路由到 workspace_tool，统一下沉到 default_chat
    for text in ("读取 hello.txt", "执行命令 echo hi", "把 a.py 里的 foo 改成 bar", "看看工作区下有什么"):
        routed = route_request(InputEnvelope(text=text, tool_mode="ask"))
        assert routed.decision.route == Route.DEFAULT_CHAT, (text, routed.decision.route)
        # 只要 tool_mode 不是 off，就把全部工具交给模型自己选
        assert routed.bundle.toolkits == ("read", "modify", "exec"), text
        assert set(routed.bundle.allowed_tools) == {
            "list_dir", "read_file", "grep_search", "glob_files",
            "write_file", "apply_patch", "execute_command",
        }, text
        assert routed.bundle.tool_mode == "ask"

    readonly = route_request(InputEnvelope(text="看看工作区下有什么", tool_mode="readonly"))
    assert readonly.bundle.toolkits == ("read",)
    assert set(readonly.bundle.allowed_tools) == {
        "list_dir", "read_file", "grep_search", "glob_files",
    }

    off = route_request(InputEnvelope(text="看看工作区下有什么", tool_mode="off"))
    assert off.bundle.allowed_tools == ()
    assert off.bundle.toolkits == ()

    # 寒暄不注入工具
    smalltalk = route_request(InputEnvelope(text="你好", tool_mode="ask"))
    assert smalltalk.decision.route == Route.SMALLTALK
    assert smalltalk.bundle.allowed_tools == ()

    # 显式 shell / command 模式仍然保留
    routed = route_request(InputEnvelope(text="ls", mode=InputMode.SHELL, tool_mode="ask"))
    assert routed.decision.route == Route.SHELL
    assert routed.bundle.name == "workspace"
    assert routed.bundle.toolkits == ("read", "modify", "exec")

    routed = route_request(InputEnvelope(text="/review", mode=InputMode.COMMAND, tool_mode="ask"))
    assert routed.decision.route == Route.COMMAND
    assert routed.bundle.name == "workspace"

    print("  [OK] workspace and explicit modes")


def test_capability_bundles():
    chat = capability_for(Route.DEFAULT_CHAT)
    assert chat.name == "chat"
    assert chat.allowed_tools == ()
    assert chat.memory_policy == MemoryPolicy.HISTORY_ONLY

    knowledge = capability_for(Route.KNOWLEDGE_TOPIC)
    assert knowledge.name == "knowledge"
    assert knowledge.memory_policy == MemoryPolicy.TOPIC
    assert knowledge.model_tier == "capable"

    # 工具由 tool_mode 决定，与路由无关
    workspace = capability_for(Route.WORKSPACE_TOOL, tool_mode="auto")
    assert workspace.name == "workspace"
    assert workspace.tool_mode == "auto"
    assert workspace.toolkits == ("read", "modify", "exec")
    assert len(workspace.allowed_tools) == 7

    default_chat = capability_for(Route.DEFAULT_CHAT, tool_mode="ask")
    assert default_chat.toolkits == ("read", "modify", "exec")
    assert len(default_chat.allowed_tools) == 7

    readonly = capability_for(Route.DEFAULT_CHAT, tool_mode="readonly")
    assert readonly.toolkits == ("read",)
    assert len(readonly.allowed_tools) == 4

    assert capability_for(Route.DEFAULT_CHAT, tool_mode="off").allowed_tools == ()

    # tools_for_bundle 输出 Function Calling 需要的 JSON Schema
    schemas = tools_for_bundle(default_chat)
    assert len(schemas) == 7
    names = {item["name"] for item in schemas}
    assert names == set(default_chat.allowed_tools)
    for item in schemas:
        assert item["input_schema"]["type"] == "object"
        assert "description" in item

    assert capability_for(Route.WORKSPACE_TOOL, "off").allowed_tools == ()
    assert capability_for(Route.WORKSPACE_TOOL, "readonly").allowed_tools == (
        "list_dir",
        "read_file",
        "grep_search",
        "glob_files",
    )

    routed = route_request(
        InputEnvelope(text="读取 hello.txt", tool_mode="off")
    )
    assert routed.bundle.allowed_tools == ()

    assert isinstance(chat, CapabilityBundle)

    assert capability_for(Route.SMALLTALK).model_tier == "fast"
    assert capability_for(Route.SMALLTALK).memory_policy == MemoryPolicy.NONE
    assert capability_for(Route.PROFILE_QUESTION).model_tier == "fast"
    assert capability_for(Route.PROFILE_QUESTION).memory_policy == MemoryPolicy.PROFILE
    assert capability_for(Route.KNOWLEDGE_TOPIC).model_tier == "capable"
    assert capability_for(Route.RECALL).model_tier == "capable"
    assert capability_for(Route.DEFAULT_CHAT).model_tier == "fast"
    # 带工具时升到 capable：fast 档（xunfei / local-lumen）工具调用能力弱
    assert capability_for(Route.WORKSPACE_TOOL, "ask").model_tier == "capable"
    assert capability_for(Route.WORKSPACE_TOOL, "off").model_tier == "fast"

    print("  [OK] capability bundles")


def test_agent_resolution():
    routed = route_request(
        InputEnvelope(text="MQTT", agent="planner")
    )
    assert routed.agent == "planner"

    routed = route_request(
        InputEnvelope(text="MQTT"),
        session_agent="knowledge",
    )
    assert routed.agent == "knowledge"

    routed = route_request(InputEnvelope(text="MQTT"))
    assert routed.agent == "knowledge"

    print("  [OK] agent resolution")


def test_route_explicit_is_pure():
    envelope = InputEnvelope(text="你好")
    first = route_explicit(envelope)
    second = route_explicit(envelope)
    assert first == second
    assert first.route == Route.SMALLTALK
    print("  [OK] route_explicit is deterministic")


if __name__ == "__main__":
    print("=" * 50)
    print("  路由 — 单元测试")
    print("=" * 50)
    print()

    try:
        test_signals()
        test_routes()
        test_workspace_routes()
        test_capability_bundles()
        test_agent_resolution()
        test_route_explicit_is_pure()
    finally:
        reset_topics()

    print()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
