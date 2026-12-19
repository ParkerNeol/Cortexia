#!/usr/bin/env python3
"""test_memory_policy.py — 记忆策略与模型层级接入测试

不调用真实 LLM、不读写真实链图。上下文辅助函数用固定文本替换。

运行:
    python tests/test_memory_policy.py
"""

import sys
import tempfile
import time
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import router
from router import (
    CapabilityBundle,
    InputEnvelope,
    MemoryPolicy,
    Route,
    capability_for,
    route_request,
)

HISTORY = [{"role": "user", "content": "HISTORY_MARKER"}]


def bundle_for(route: Route, tool_mode: str = "off") -> CapabilityBundle:
    return capability_for(route, tool_mode)


def test_build_memory_context():
    import cortexia_api as api

    original = {
        "_user_context": api._user_context,
        "_l0_context": api._l0_context,
        "_facts_context": api._facts_context,
        "_semantic_context": api._semantic_context,
        "_chain_context": api._chain_context,
        "_memory_probe_requested": api._memory_probe_requested,
        "_recent_tails_context": api._recent_tails_context,
        "note_searcher": api.note_searcher,
    }
    api._user_context = lambda: "PROFILE_MARKER"
    api._l0_context = lambda: "L0_MARKER"
    api._facts_context = lambda message: "FACTS_MARKER"
    api._semantic_context = lambda message, session_id="", force=False: ("", set())
    api._chain_context = lambda message, top_k=3, exclude_ids=None, session_id="": "CHAIN_MARKER"
    api._memory_probe_requested = lambda message: "你忘了" in message
    api._recent_tails_context = lambda limit=5, exclude_ids=None, session_id="": "TAILS_MARKER"

    class FakeCloud:
        def retrieve(self, message):
            return {"notes": [{"title": "NOTE_MARKER", "type": "note", "score": 0.9}]}

    try:
        api.note_searcher = FakeCloud()

        block, cloud = api._build_memory_context(
            "你好", HISTORY, bundle_for(Route.SMALLTALK)
        )
        assert block == "", block
        assert cloud == {}
        assert "HISTORY_MARKER" not in block
        assert "PROFILE_MARKER" not in block

        block, cloud = api._build_memory_context(
            "我是什么样的人", HISTORY, bundle_for(Route.PROFILE_QUESTION)
        )
        assert "PROFILE_MARKER" in block
        assert "FACTS_MARKER" in block
        assert "HISTORY_MARKER" not in block
        assert cloud == {}

        block, cloud = api._build_memory_context(
            "今天天气怎么样", HISTORY, bundle_for(Route.DEFAULT_CHAT)
        )
        assert "HISTORY_MARKER" in block
        # 默认闲聊也常驻画像与事实底片，否则随口一问就失忆
        assert "L0_MARKER" in block
        assert "FACTS_MARKER" in block
        # 关键词召回是确定性快路径，每轮都跑；语义召回负责口语匹配
        assert "CHAIN_MARKER" in block

        # 用户指控"你忘了"：强制补链图召回
        block, cloud = api._build_memory_context(
            "你忘了，我之前说过我吃鱼油", HISTORY, bundle_for(Route.DEFAULT_CHAT)
        )
        assert "CHAIN_MARKER" in block

        block, cloud = api._build_memory_context(
            "MQTT", HISTORY, bundle_for(Route.KNOWLEDGE_TOPIC)
        )
        assert "CHAIN_MARKER" in block
        assert "NOTE_MARKER" in block
        # 知识问题也要带对话历史，否则多轮追问会断片
        assert "HISTORY_MARKER" in block
        assert cloud.get("notes")

        block, cloud = api._build_memory_context(
            "我们之前聊过什么", HISTORY, bundle_for(Route.RECALL)
        )
        assert "HISTORY_MARKER" in block
        assert "TAILS_MARKER" in block
        assert "FACTS_MARKER" in block
        assert "CHAIN_MARKER" in block
        assert "NOTE_MARKER" not in block
        assert cloud == {}
    finally:
        api._user_context = original["_user_context"]
        api._l0_context = original["_l0_context"]
        api._facts_context = original["_facts_context"]
        api._semantic_context = original["_semantic_context"]
        api._chain_context = original["_chain_context"]
        api._memory_probe_requested = original["_memory_probe_requested"]
        api._recent_tails_context = original["_recent_tails_context"]
        api.note_searcher = original["note_searcher"]

    print("  [OK] memory policy context assembly")


def test_process_chat_tier_and_context():
    import cortexia_api as api

    original = {
        "get_config": api.cx.get_config,
        "call_llm": api.cx.call_llm_with_failover,
        "user_context": api._user_context,
        "l0_context": api._l0_context,
        "facts_context": api._facts_context,
        "semantic_context": api._semantic_context,
        "chain_context": api._chain_context,
        "recent_tails": api._recent_tails_context,
        "note_searcher": api.note_searcher,
        "topic_index": router._TOPIC_INDEX_CACHE,
        "topic_at": router._TOPIC_INDEX_AT,
    }

    captured = []

    def fake_llm(cfg, tier, system, user, **kwargs):
        captured.append({"tier": tier, "system": system, "user": user})
        return "ok"

    try:
        api.cx.get_config = lambda: {}
        api.cx.call_llm_with_failover = fake_llm
        api._user_context = lambda: "PROFILE_MARKER"
        api._l0_context = lambda: "L0_MARKER"
        api._facts_context = lambda message: "FACTS_MARKER"
        api._semantic_context = lambda message, session_id="", force=False: ("", set())
        api._chain_context = lambda message, top_k=3, exclude_ids=None, session_id="": "CHAIN_MARKER"
        api._recent_tails_context = lambda limit=5, exclude_ids=None, session_id="": "TAILS_MARKER"
        api.note_searcher = None
        router._TOPIC_INDEX_CACHE = ("MQTT",)
        router._TOPIC_INDEX_AT = time.time()

        api._process_chat("你好", HISTORY)
        assert captured[-1]["tier"] == "fast"
        # 系统提示词 = 路由提示词 + 用户长期偏好（可能为空）
        assert captured[-1]["system"].startswith(router.SMALLTALK_PROMPT)
        assert "HISTORY_MARKER" not in captured[-1]["user"]
        assert "PROFILE_MARKER" not in captured[-1]["user"]

        api._process_chat("我是什么样的人", HISTORY)
        assert captured[-1]["tier"] == "fast"
        assert captured[-1]["system"].startswith(router.PROFILE_PROMPT)
        assert "PROFILE_MARKER" in captured[-1]["user"]
        assert "HISTORY_MARKER" not in captured[-1]["user"]

        api._process_chat("MQTT 有什么特点", HISTORY)
        assert captured[-1]["tier"] == "capable"
        assert captured[-1]["system"].startswith(router.KNOWLEDGE_PROMPT)
        assert "CHAIN_MARKER" in captured[-1]["user"]

        api._process_chat("今天天气怎么样", HISTORY)
        assert captured[-1]["tier"] == "fast"
        assert captured[-1]["system"].startswith(router.CHAT_PROMPT)
        assert "HISTORY_MARKER" in captured[-1]["user"]
        assert "L0_MARKER" in captured[-1]["user"]
    finally:
        api.cx.get_config = original["get_config"]
        api.cx.call_llm_with_failover = original["call_llm"]
        api._user_context = original["user_context"]
        api._l0_context = original["l0_context"]
        api._facts_context = original["facts_context"]
        api._semantic_context = original["semantic_context"]
        api._chain_context = original["chain_context"]
        api._recent_tails_context = original["recent_tails"]
        api.note_searcher = original["note_searcher"]
        router._TOPIC_INDEX_CACHE = original["topic_index"]
        router._TOPIC_INDEX_AT = original["topic_at"]

    print("  [OK] process_chat tier and context")


def test_route_tier_mapping():
    assert route_request(InputEnvelope(text="你好")).bundle.model_tier == "fast"
    assert (
        route_request(InputEnvelope(text="我是什么样的人")).bundle.model_tier
        == "fast"
    )
    assert (
        route_request(InputEnvelope(text="MQTT")).bundle.model_tier == "capable"
    )
    assert (
        route_request(InputEnvelope(text="我们之前聊过什么")).bundle.model_tier
        == "capable"
    )
    assert route_request(InputEnvelope(text="今天天气怎么样")).bundle.model_tier == "fast"
    print("  [OK] route tier mapping")


if __name__ == "__main__":
    print("=" * 50)
    print("  记忆策略 — 单元测试")
    print("=" * 50)
    print()

    old_cache = router._TOPIC_INDEX_CACHE
    old_at = router._TOPIC_INDEX_AT
    router._TOPIC_INDEX_CACHE = ("MQTT",)
    router._TOPIC_INDEX_AT = time.time()
    try:
        test_build_memory_context()
        test_process_chat_tier_and_context()
        test_route_tier_mapping()
    finally:
        router._TOPIC_INDEX_CACHE = old_cache
        router._TOPIC_INDEX_AT = old_at

    print()
    print("=" * 50)
    print("  全部测试通过 [OK]")
    print("=" * 50)
