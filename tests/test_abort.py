#!/usr/bin/env python3
"""test_abort.py — Esc 中断与 trust 模式测试

覆盖：中断标志、trust 模式跳过审批、中断时工具被拒、reset 恢复。

运行:
    python tests/test_abort.py
"""

import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

import cortexia_abort as ab
from cortexia_permissions import ToolPermission
from cortexia_workspace_tools import WorkspaceToolContext


def test_reset_clears_flag():
    ab.abort()
    assert ab.is_aborted()
    ab.reset()
    assert not ab.is_aborted()


def test_check_raises_when_aborted():
    ab.reset()
    ab.abort()
    try:
        ab.check()
        assert False, "应该抛 Aborted"
    except ab.Aborted:
        pass
    finally:
        ab.reset()


def test_trust_mode_skips_approval():
    ab.reset()
    calls = []
    perm = ToolPermission("trust", approver=lambda *a: calls.append(1) or "once")
    ctx = WorkspaceToolContext(VAULT_DIR, perm)
    result = ctx.execute_one("claw_wait", {"seconds": 0})
    assert result.get("ok") is True, result
    assert calls == [], f"trust 模式不该调 approver，实际调了 {len(calls)} 次"


def test_trust_mode_blocked_by_abort():
    ab.reset()
    ab.abort()
    try:
        ctx = WorkspaceToolContext(VAULT_DIR, ToolPermission("trust"))
        result = ctx.execute_one("claw_click", {"x": 10, "y": 10})
        assert result.get("aborted") is True, result
    finally:
        ab.reset()


def test_ask_mode_still_approves():
    """ask 模式下 high 风险仍要审批（确认 trust 没影响其他模式）。"""
    ab.reset()
    calls = []
    perm = ToolPermission("ask", approver=lambda *a: calls.append(1) or "reject")
    ctx = WorkspaceToolContext(VAULT_DIR, perm)
    result = ctx.execute_one("claw_click", {"x": 10, "y": 10})
    assert result.get("denied") is True, result
    assert len(calls) == 1, "ask 模式应该调一次 approver"


def test_readonly_mode_blocks_action():
    ab.reset()
    ctx = WorkspaceToolContext(VAULT_DIR, ToolPermission("readonly"))
    result = ctx.execute_one("claw_click", {"x": 10, "y": 10})
    assert result.get("denied") is True, result


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ok   {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {exc}")
        except Exception as exc:
            failed += 1
            print(f"  ERR  {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
