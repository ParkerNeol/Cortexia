#!/usr/bin/env python3
"""test_stall_watchdog.py — 工具循环原地打转看门狗测试

覆盖：
- 有效进展判定：tmp/ 探测脚本、只读命令、失败/未通过的审计不算进展；
  真实文件写入、--apply 命令、审计全通过、带 undo 的写操作才算；
  硬件早期的找料/建工程/开文档算诊断进展，eda_invoke 只认写 API
- 连续无进展到阈值会提醒；到中止阈值只中止「重复的无意义尝试」，
  不整体中止本轮任务，其它工具继续执行
- 同类探测命令（pour_probe1/2/3…）重复到阈值会被中止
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


def test_eda_setup_counts_as_progress():
    """硬件流程早期：找料/建工程/开文档/写 JS 属于推进，不是原地打转。"""
    assert cx._tool_diag_signal("eda_search", {"query": "AMS1117"}, {"ok": True})
    assert cx._tool_diag_signal("eda_paths", {}, {"ok": True})
    assert cx._tool_diag_signal("eda_project_manage", {"action": "create"}, {"ok": True})
    assert cx._tool_diag_signal("eda_open", {"path": ""}, {"ok": True})
    # 失败/中止的找料不算
    assert not cx._tool_diag_signal(
        "eda_search", {"query": "x"}, {"ok": False, "error": "boom"})
    # eda_invoke 里出现写 API 才算进展，纯读取不算
    assert cx._tool_progress_signal(
        "eda_invoke", {"code": "await eda.external.cortexia.placeComponents(...)"},
        {"ok": True})
    # v2 封套判 partial（业务结果无法判定）但代码是写操作，JS 已执行，算进展
    assert cx._tool_progress_signal(
        "eda_invoke", {"code": "await eda.external.cortexia.placeComponents(...)"},
        {"ok": False, "error_code": "PARTIAL",
         "_meta": {"status": "partial"}})
    assert not cx._tool_progress_signal(
        "eda_invoke", {"code": "await eda.external.cortexia.placeComponents(...)"},
        {"ok": False, "error_code": "EXTERNAL_ERROR",
         "_meta": {"status": "failed"}})
    assert not cx._tool_progress_signal(
        "eda_invoke", {"code": "return await eda.pcb_PrimitiveComponent.getAll();"},
        {"ok": True})
    print("  [OK] 硬件选型/建工程算进展，eda_invoke 只认写操作")



    """partial 但真改了板子（带 undo）算进展；死结交质量看门狗，不算硬失败。"""
    partial_route = {
        "ok": True,
        "_meta": {"status": "partial", "undo": {"token": "s1"},
                  "failed_nets": ["N1"], "evidence": [{"kind": "route", "ok": False}]}}
    assert cx._tool_progress_signal("pcb_route", {}, partial_route), "partial+undo 应算进展"
    # 同样 partial 但没有任何副作用（无 undo）不算进展
    partial_noside = {"ok": True, "_meta": {"status": "partial",
                                            "evidence": [{"kind": "route", "ok": False}]}}
    assert not cx._tool_progress_signal("pcb_route", {}, partial_noside)
    # 连续失败计数：partial+undo 不算硬失败，避免把工具锁死
    assert not cx._result_hard_failed(partial_route)
    assert cx._result_hard_failed(partial_noside)
    assert cx._result_hard_failed({"ok": False, "error": "boom"})
    print("  [OK] partial 写操作算进展且不进连续失败计数")


def test_partial_route_loop_not_aborted():
    """一串 partial（每次带 undo）不该被判打转，循环继续不中止。"""
    steps = [
        ("pcb_route", {"pass_no": i},
         {"ok": True, "_meta": {"status": "partial", "undo": {"token": f"s{i}"},
                                "failed_nets": ["N1"],
                                "evidence": [{"kind": "route", "ok": False}]}})
        for i in range(1, 12)
    ]
    cfg = {"tool_loop": {"stall_nudge_at": 2, "stall_warn_at": 3,
                         "stall_stop_at": 4, "max_tool_calls": 50}}
    text, trace, executed, seen_user = _run("继续改板子，直到能用为止", steps, cfg=cfg)
    assert len(executed) == len(steps), executed
    assert "已中止本轮" not in text, text
    assert not any("没有产生可验证的进展" in m for m in seen_user), seen_user
    print("  [OK] 连续 partial 布通一部分不会触发中止")


def test_quality_improvement_resets_stall():
    """关键指标（DRC 计数）在改善的那一步要清零停摆计数，哪怕只读分析不算进展。"""
    def probe(i):
        return ("execute_command", {"command": f"python -c \"print({i})\""}, {"ok": True})
    def drc(count):
        return ("pcb_check_drc", {"n": count},
                {"ok": True, "count": count,
                 "_meta": {"status": "success",
                           "evidence": [{"kind": "drc", "ok": False}]}})
    steps = [probe(1), probe(2), probe(3), drc(100),
             probe(4), probe(5), probe(6), drc(80)]
    cfg = {"tool_loop": {"stall_nudge_at": 2, "stall_warn_at": 3,
                         "stall_stop_at": 4, "max_tool_calls": 50}}
    text, trace, executed, seen_user = _run("继续改板子", steps, cfg=cfg)
    assert len(executed) == len(steps), executed
    assert "已中止本轮" not in text, text
    print("  [OK] DRC 指标改善会清零停摆计数")


def test_stall_blocks_repeated_attempt_not_whole_task():
    """连续无进展到阈值：只中止重复的那个尝试，不整体中止本轮任务。"""
    steps = [
        ("execute_command", {"command": f"PYTHONPATH=. python tmp/pour_probe{i}.py"},
         {"ok": True, "stdout": "no fill"})
        for i in range(1, 20)
    ]
    cfg = {"tool_loop": {"stall_nudge_at": 2, "stall_warn_at": 3,
                         "stall_stop_at": 4, "max_tool_calls": 50}}
    text, trace, executed, seen_user = _run("改一下文件", steps, cfg=cfg,
                                            final_text="阶段汇报：已定位到顶层铺铜")
    # 前 4 步执行；停摆命中后同一族探测命令被中止，后续不再执行
    assert len(executed) == 4, executed
    assert any("没有产生可验证的进展" in m for m in seen_user), seen_user
    assert any("重复的无意义尝试已中止" in m for m in seen_user), seen_user
    # 只中止重复尝试，不作整轮中止
    assert "已中止本轮" not in text, text
    assert "阶段汇报" in text, text
    # 被中止的调用返回可识别错误，模型能据此换路径
    blocked = [t for t in trace if isinstance(t.get("result"), dict)
               and t["result"].get("error_code") == "REPEATED_ATTEMPT_ABORTED"]
    assert blocked, trace
    print("  [OK] 无进展只中止重复尝试，不整体中止")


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


def test_diag_signal_rules():
    assert cx._tool_diag_signal("pcb_drc_config", {"action": "get"}, {"ok": True})
    assert cx._tool_diag_signal("pcb_drc_config", {"action": "get_config"}, {"ok": True})
    # 同一工具的写动作不算诊断读
    assert not cx._tool_diag_signal("pcb_drc_config", {"action": "set_pour_connect"}, {"ok": True})
    assert cx._tool_diag_signal("pcb_drc_config", {"action": "pour_connect_get"}, {"ok": True})
    # 铺铜诊断读（status/verify）算进展，避免排障时被误判原地打转
    assert cx._tool_diag_signal("pcb_pour", {"action": "status"}, {"ok": True})
    assert cx._tool_diag_signal("pcb_pour", {"action": "verify"}, {"ok": True})
    assert not cx._tool_diag_signal("pcb_pour", {"action": "rebuild"}, {"ok": True})
    assert cx._tool_diag_signal("pcb_query", {"net": "GND"}, {"ok": True})
    assert cx._tool_diag_signal(
        "pcb_check_drc", {},
        {"ok": True, "count": 5, "_meta": {"status": "success",
                                           "evidence": [{"kind": "drc", "ok": False}]}})
    # 失败/非 EDA 工具不算
    assert not cx._tool_diag_signal("pcb_query", {}, {"ok": False, "error": "x"})
    assert not cx._tool_diag_signal("write_file", {"file_path": "a"}, {"ok": True})
    print("  [OK] 只读 EDA 诊断信号判定")


def test_diag_reads_within_budget_not_aborted():
    """连续只读诊断读在额度内不该被判原地打转中止（先诊断再动手）。"""
    def diag(i):
        return ("pcb_drc_config", {"action": "get", "i": i},
                {"ok": True, "_meta": {"status": "success"}})
    steps = [diag(i) for i in range(1, 7)]
    cfg = {"tool_loop": {"stall_nudge_at": 2, "stall_warn_at": 3,
                         "stall_stop_at": 4, "stall_diag_budget": 10,
                         "max_tool_calls": 50}}
    text, trace, executed, seen_user = _run("继续改板子", steps, cfg=cfg)
    assert len(executed) == len(steps), executed
    assert "已中止本轮" not in text, text
    print("  [OK] 诊断读在额度内不清零但也不中止（先诊断再动手）")


def test_diag_budget_exhausted_blocks_repeated_read():
    """诊断额度用完后仍只读空转：只中止重复的只读尝试，不整体中止。"""
    def diag(i):
        return ("pcb_drc_config", {"action": "get", "i": i},
                {"ok": True, "_meta": {"status": "success"}})
    steps = [diag(i) for i in range(1, 30)]
    cfg = {"tool_loop": {"stall_nudge_at": 0, "stall_warn_at": 0,
                         "stall_stop_at": 3, "stall_diag_budget": 2,
                         "max_tool_calls": 50}}
    text, trace, executed, seen_user = _run("继续改板子", steps, cfg=cfg)
    # 2 步诊断额度 + 3 步无进展后触发，把重复的 pcb_drc_config:get 中止
    assert len(executed) == 5, executed
    assert "已中止本轮" not in text, text
    blocked = [t for t in trace if isinstance(t.get("result"), dict)
               and t["result"].get("error_code") == "REPEATED_ATTEMPT_ABORTED"]
    assert blocked, trace
    print("  [OK] 诊断额度用完后只中止重复只读尝试")


def test_blocked_attempt_does_not_stop_other_work():
    """重复尝试被中止后，本轮其它工具照常执行，任务继续。"""
    def probe(i):
        return ("execute_command",
                {"command": f"PYTHONPATH=. python tmp/pour_probe{i}.py"}, {"ok": True})
    steps = [probe(i) for i in range(1, 5)] + [
        ("write_file", {"file_path": "src/app.py", "content": "x"}, {"ok": True}),
        ("pcb_route", {"pass_no": 1},
         {"ok": True, "_meta": {"status": "success", "undo": {"token": "s1"}}}),
    ] + [probe(9)]
    cfg = {"tool_loop": {"stall_nudge_at": 2, "stall_warn_at": 3,
                         "stall_stop_at": 4, "max_tool_calls": 50}}
    text, trace, executed, seen_user = _run("改一下文件并布通", steps, cfg=cfg)
    assert "write_file" in executed and "pcb_route" in executed, executed
    # 4 次探测被中止后，真实进展解除封锁，第 5 次探测又能正常执行
    assert len(executed) == 7, executed
    assert "已中止本轮" not in text, text
    print("  [OK] 中止重复尝试后其它工具照常执行，真实进展会解除封锁")


def test_incident_like_search_flow_not_aborted():
    """复现事故：硬件准备阶段连续多次 eda_search 不应触发整轮中止。"""
    steps = [
        ("eda_search", {"query": f"part-{i}"},
         {"ok": True, "value": {"total": 3, "items": []}})
        for i in range(20)
    ]
    text, trace, executed, seen_user = _run(
        "设计一个 USB-C LED 小板", steps,
        cfg={"tool_loop": {"max_tool_calls": 60}},
        final_text="选型完成")
    assert len(executed) == len(steps), executed
    assert "已中止本轮" not in text, text
    print("  [OK] 事故型连续找料不会被整轮中止")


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
