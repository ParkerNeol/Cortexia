#!/usr/bin/env python3
"""test_router_toolkits.py — 续接指令的工具放行测试

回归点：用户说“继续”时不能因为 conversational 只给只读组，
否则 write_file / execute_command 不在工具列表里，模型会误判“没有写入能力”。

运行:
    python tests/test_router_toolkits.py
"""

import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

from router import Route, InputMode, capability_for, _is_conversational, _is_continuation


def test_continuation_detection():
    assert _is_continuation("继续")
    assert _is_continuation("继续做")
    assert _is_continuation("接着")
    # 重试上一步：措辞不是“继续”，但语义一样，不能拿走写工具
    assert _is_continuation("再试一下")
    assert _is_continuation("现在应该可以用了，再试一下")
    assert _is_continuation("还是不行，再试试")
    assert not _is_continuation("验证一下")
    assert not _is_continuation("继续改 README")
    assert not _is_continuation("好")


def test_task_active_keeps_tools():
    """会话上轮已经拿到写工具时，任何短句都按续接处理。"""
    from router import InputEnvelope, route_request
    envelope = InputEnvelope(text="好了吗", mode=InputMode.NORMAL, tool_mode="auto")
    bundle = route_request(envelope, task_active=True).bundle
    assert {"write_file", "apply_patch", "execute_command"} & set(bundle.allowed_tools)
    assert bundle.toolkits != ("read",)


def test_continuation_keeps_write_tools():
    bundle = capability_for(Route.DEFAULT_CHAT, "auto", conversational=True, continuation=True)
    assert bundle.toolkits == ("read", "modify", "exec")
    assert {"write_file", "apply_patch", "execute_command"} & set(bundle.allowed_tools)


def test_verification_stays_readonly():
    bundle = capability_for(Route.DEFAULT_CHAT, "auto", conversational=True, continuation=False)
    assert bundle.toolkits == ("read",)


def test_readonly_mode_still_blocks_writes():
    bundle = capability_for(Route.DEFAULT_CHAT, "readonly", conversational=True, continuation=True)
    assert bundle.toolkits == ("read",)


def main():
    test_continuation_detection()
    test_task_active_keeps_tools()
    test_continuation_keeps_write_tools()
    test_verification_stays_readonly()
    test_readonly_mode_still_blocks_writes()
    print("全部通过")


if __name__ == "__main__":
    main()