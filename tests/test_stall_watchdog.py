#!/usr/bin/env python3
"""test_stall_watchdog.py — 工具循环原地打转看门狗测试

覆盖：
- 有效进展判定：tmp/ 探测脚本、只读命令、失败/未通过的审计不算进展；
  真实文件写入、--apply 命令、审计全通过、带 undo 的写操作才算
- 连续无进展到阈值会提醒，到中止阈值会强制结束本轮并带中止说明
- 同类探测命令（pour_probe1/2/3…）重复到阈值会提醒停止探测
- 中间出现真实进展会清零停摆计数

运行:
    python -I tests/test_stall_watchdog.py
"""

import importlib.util
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

spec = importlib.util.spec_from_file_location(
    "cx_stall_watchdog_test", str(VAULT_DIR / "cortexia-ai.py"))
cx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cx)


def _run(user_prompt, tool_steps, cfg=None, final_text="收尾汇报"):
    """tool_steps: [(name, tool_input, result), ...]，每步一个工具调用。"""
    queue = [
        ("", [{"id": f"c{i}", "name": name, "input": inp}], "")
        for i, (name, inp, _res) in enumerate(tool_steps)
    ]
    results = [res for _name, _inp, res in tool_steps]
    seen_user = []
    executed = []

    def fake_llm(cfg_, system_prompt, messages, tools, requires_vision=False, **kwargs):
        for m in messages:
            if m.get("role") == "user":
                seen_user.append(str(m.get("content")))
        if not queue:
            return final_text, [], ""
        return queue.pop(0)

    def fake_execute(name, tool_input):
        executed.append(name)
        return results.pop(0)

    original = cx.call_llm_with_tools
    cx.call_llm_with_tools = fake_llm
    try:
        text, trace = cx.run_tool_loop(
            cfg or {}, "system", user_prompt, [{"name": "dummy"}],
            fake_execute, max_steps=40,
        )
    finally:
        cx.call_llm_with_tools = original
    return text, trace, executed, seen_user


def test_progress_signal_rules():
    probe = {"ok": True, "stdout": "fill=0"}
    assert not cx._tool_progress_signal(
        "execute_command", {"command": "PYTHONPATH=. python tmp/pour_probe15.py"}, probe)
    assert not cx._tool_progress_signal(
        "write_file", {"file_path": "tmp/pour_probe16.py", "content": "x"},
        {"ok": True})
    assert cx._tool_progress_signal(
        "write_file", {"file_path": "src/app.py", "content": "x"}, {"ok": True})
    assert cx._tool_progress_signal(
        "execute_command", {"command": "python tmp/fix.py --apply"}, probe)
    assert not cx._tool_progress_signal(
        "execute_command", {"command": "python tmp/fix.py"}, probe)
    # 审计未通过不算进展；证据全通过才算
    failed_audit = {"ok": True, "rules": [],
                    "_meta": {"status": "success",
                              "evidence": [{"kind": "audit", "ok": False}]}}
    passed_audit = {"ok": True, "rules": [],
                    "_meta": {"status": "success",
                              "evidence": [{"kind": "audit", "ok": True}]}}
    assert not cx._tool_progress_signal("pcb_audit", {}, failed_audit)
    assert cx._tool_progress_signal("pcb_audit", {}, passed_audit)
    # 失败/超时的调用不算
    assert not cx._tool_progress_signal(
        "execute_command", {"command": "python tmp/fix.py --apply"},
        {"error": "超时", "ok": False})
    # 带 undo 的写操作算
    assert cx._tool_progress_signal(
        "pcb_pour", {"action": "modify"},
        {"ok": True, "_meta": {"status": "success", "undo": {"token": "t1"}}})
    print("  [OK] 有效进展判定")


def test_stall_aborts_probe_loop():
    steps = [
        ("execute_command", {"command": f"PYTHONPATH=. python tmp/pour_probe{i}.py"},
         {"ok": True, "stdout": "no fill"})
        for i in range(1, 20)
    ]
    cfg = {"tool_loop": {"stall_nudge_at": 2, "stall_warn_at": 3,
                         "stall_stop_at": 4, "max_tool_calls": 50}}
    text, trace, executed, seen_user = _run("改一下文件", steps, cfg=cfg,
                                            final_text="阶段汇报：已定位到顶层铺铜")
    assert len(executed) == 4, executed
    assert any("没有产生可验证的进展" in m for m in seen_user), seen_user
    assert any("会被强制中止" in m for m in seen_user), seen_user
    assert "已中止本轮" in text, text
    assert "阶段汇报" in text, text
    assert not any("步数已用尽" in m for m in seen_user), "中止时不应再追加步数用尽提示"
    print("  [OK] 连续无进展会提醒并最终强制中止")


def test_progress_resets_stall_counter():
    probe = ("execute_command", {"command": "PYTHONPATH=. python tmp/pour_probe.py"},
             {"ok": True})
    real = ("execute_command", {"command": "python tmp/fix.py --apply"}, {"ok": True})
    steps = [probe, probe, real, probe, probe, real, probe, probe]
    cfg = {"tool_loop": {"stall_nudge_at": 2, "stall_warn_at": 3,
                         "stall_stop_at": 4, "max_tool_calls": 50}}
    text, trace, executed, seen_user = _run("改一下文件", steps, cfg=cfg)
    assert len(executed) == len(steps), executed
    assert "已中止本轮" not in text, text
    assert not any("会被强制中止" in m for m in seen_user), seen_user
    print("  [OK] 出现真实进展会清零停摆计数")


def test_probe_family_nudge():
    steps = [
        ("execute_command", {"command": f"PYTHONPATH=. python tmp/pour_probe{i}.py 2>&1"},
         {"ok": True})
        for i in range(1, 4)
    ]
    cfg = {"tool_loop": {"stall_nudge_at": 0, "stall_warn_at": 0,
                         "stall_stop_at": 0, "max_tool_calls": 50}}
    text, trace, executed, seen_user = _run("看看这个文件", steps, cfg=cfg)
    assert len(executed) == 3, executed
    hits = [m for m in seen_user if "同一类命令重复探测 3 次" in m]
    assert hits, seen_user
    assert "pour_probe#.py" in hits[0], hits[0]
    print("  [OK] 同类探测脚本重复会提醒")


def test_readonly_question_not_limited():
    # 非修改类任务（普通问答/调研）不启用停摆看门狗
    steps = [
        ("execute_command", {"command": f"python -c \"print({i})\""}, {"ok": True})
        for i in range(1, 10)
    ]
    cfg = {"tool_loop": {"stall_nudge_at": 2, "stall_warn_at": 3,
                         "stall_stop_at": 4, "max_tool_calls": 50}}
    text, trace, executed, seen_user = _run("这个项目有什么帮助", steps, cfg=cfg)
    assert len(executed) == len(steps), executed
    assert "已中止本轮" not in text, text
    assert not any("没有产生可验证的进展" in m for m in seen_user), seen_user
    print("  [OK] 普通问答不触发停摆中止")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"  FAIL {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
