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


def test_abort_source_tracked():
    ab.reset()
    ab.abort(source="远程急停 /abort")
    try:
        assert ab.abort_source() == "远程急停 /abort"
        assert "远程急停" in ab.abort_message()
        try:
            ab.check()
            assert False, "应该抛 Aborted"
        except ab.Aborted as exc:
            assert "远程急停" in str(exc)
    finally:
        ab.reset()
    assert ab.abort_source() == ""


def test_abort_task_source_isolated():
    ab.reset()
    ab.abort_task("q1", source="任务取消")
    try:
        assert ab.is_aborted("q1") and not ab.is_aborted("q2")
        assert "任务取消" in ab.abort_message("q1")
        assert ab.abort_source() == ""
    finally:
        ab.clear_task("q1")


def test_plugin_tool_respects_task_abort():
    ab.reset()
    ab.clear_task("q-plugin")
    ab.abort_task("q-plugin", source="任务取消")
    try:
        ctx = WorkspaceToolContext(VAULT_DIR, ToolPermission("trust"), task_id="q-plugin")
        result = ctx._execute_plugin_tool("eda_status", {})
        assert result.get("aborted") is True, result
        assert "任务取消" in str(result.get("error")), result
    finally:
        ab.clear_task("q-plugin")


def test_automation_context():
    ab.reset()
    assert not ab.automation_active()
    with ab.automation():
        assert ab.automation_active()
        with ab.automation():
            assert ab.automation_active()
        assert ab.automation_active()
    assert not ab.automation_active()


def test_foreground_scope_ignores_other_windows():
    """Esc 只在 Cortexia 前台或桌面自动化中生效：普通窗口不算。"""
    if sys.platform != "win32":
        return
    import ctypes

    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    if "cortexia" in buf.value.lower():
        return  # 当前正好是 Cortexia 前台，跳过
    assert ab._foreground_is_cortexia() is False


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
