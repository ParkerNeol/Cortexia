#!/usr/bin/env python3
"""test_tool_loop_delivery.py — 工具循环交付闸门测试

覆盖：
- 修改类任务里模型只说“先写入”但不调工具 → 被拉回并强制写入
- 预算被探索吃光 → 自动追加一小段只用于交付的额度
- 写入后没回读 → 最终回答带未验证提示
- 非修改类问题不触发闸门
"""

import importlib.util
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))

spec = importlib.util.spec_from_file_location(
    "cx_tool_loop_test", str(VAULT_DIR / "cortexia-ai.py"))
cx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cx)


def _run(user_prompt, responses, cfg=None, max_steps=10):
    queue = list(responses)
    calls_seen = []

    def fake_llm(cfg_, system_prompt, messages, tools, requires_vision=False, **kwargs):
        if not queue:
            return "没有更多脚本", [], ""
        return queue.pop(0)

    def fake_execute(name, tool_input):
        calls_seen.append(name)
        return {"ok": True, "tool": name}

    original = cx.call_llm_with_tools
    cx.call_llm_with_tools = fake_llm
    try:
        text, trace = cx.run_tool_loop(
            cfg or {}, "system", user_prompt, [{"name": "dummy"}],
            fake_execute, max_steps=max_steps,
        )
    finally:
        cx.call_llm_with_tools = original
    return text, trace, calls_seen


def test_requires_delivery():
    assert cx._requires_delivery("改一下固件")
    assert cx._requires_delivery("按这个改")
    assert cx._requires_delivery("帮我修复这个函数")
    assert not cx._requires_delivery("这个项目对开发有什么帮助")
    assert not cx._requires_delivery("给我一段代码看看")
    # 上下文块里出现“修改”不能把普通问题误判成修改任务
    assert not cx._requires_delivery(
        "用户消息：这个项目有什么帮助\n\n上次我们修改了经验层判据。")
    assert cx._requires_delivery(
        "用户消息：按这个改\n\n上次我们修改了经验层判据。")
    print("  [OK] 修改意图识别")


def test_promise_is_nudged_into_write():
    responses = [
        ("先写入 05_radar.h、07_mqtt.h，再逐条 diff。", [], ""),
        ("", [{"id": "c1", "name": "write_file", "input": {"path": "x"}}], ""),
        ("", [{"id": "c2", "name": "read_file", "input": {"path": "x"}}], ""),
        ("已经改完，diff 如下。", [], ""),
    ]
    text, trace, calls = _run("按这个改", responses)
    assert calls == ["write_file", "read_file"], calls
    assert "未完成实际修改" not in text, text
    assert "没有回读验证" not in text, text
    print("  [OK] 只说不做被强制交付")


def test_promise_without_tools_flags_unfinished():
    responses = [("我来改，下一轮写入。", [], "")] * 8
    text, trace, calls = _run("改一下固件", responses)
    assert not calls, calls
    assert "未完成实际修改" in text, text
    print("  [OK] 反复承诺不执行会标记未完成")


def test_budget_exhaustion_reserves_delivery():
    responses = [
        ("", [{"id": "r1", "name": "read_file", "input": {"path": "a"}}], ""),
        ("", [{"id": "r2", "name": "read_file", "input": {"path": "b"}}], ""),
        ("", [{"id": "r3", "name": "read_file", "input": {"path": "c"}}], ""),
        ("", [{"id": "g1", "name": "grep_search", "input": {"pattern": "x"}}], ""),
        ("", [{"id": "w1", "name": "write_file", "input": {"path": "a"}}], ""),
        ("", [{"id": "v1", "name": "read_file", "input": {"path": "a"}}], ""),
        ("已经落盘。", [], ""),
    ]
    text, trace, calls = _run(
        "改一下文件", responses, cfg={"tool_loop": {"max_tool_calls": 2}},
        max_steps=10,
    )
    assert "grep_search" not in calls, calls
    assert "write_file" in calls, calls
    assert "未完成实际修改" not in text, text
    print("  [OK] 预算耗尽后仍留出交付额度")


def test_write_without_readback_warns():
    responses = [
        ("", [{"id": "w1", "name": "write_file", "input": {"path": "x"}}], ""),
        ("已经改完。", [], ""),
    ]
    text, trace, calls = _run("改一下文件", responses)
    assert calls == ["write_file"], calls
    assert "没有回读验证" in text, text
    print("  [OK] 写入未回读会被标记")


def test_non_delivery_question_not_nudged():
    responses = [("这个项目主要价值在治理材料。", [], "")]
    text, trace, calls = _run("这个项目有什么帮助", responses)
    assert text == "这个项目主要价值在治理材料。", text
    assert not calls
    print("  [OK] 非修改问题不触发闸门")


def test_hardware_task_detection():
    assert cx._is_hardware_design_task("用户消息：帮我设计一个24V转5V的DCDC模块")
    # 硬件语境里说“继续”，即使当前那句没有硬件名词也算同一长流程
    assert cx._is_hardware_design_task(
        "用户消息：继续往下做\n\n对话历史：助手：已建 DCDC 模块工程。")
    # 纯硬件知识问题不是设计任务
    assert not cx._is_hardware_design_task("用户消息：DCDC 的纹波怎么算？")
    assert not cx._is_hardware_design_task(
        "用户消息：这个项目有什么帮助\n\n对话历史：上次聊了治理材料。")
    print("  [OK] 硬件长流程识别")


def test_hardware_flow_nudges_until_done():
    responses = [
        ("已建工程，下一步继续放器件。", [], ""),                       # 中途停 → 拉回
        ("", [{"id": "e1", "name": "eda_invoke", "input": {}}], ""),
        ("这一轮没做完，卡点：缺电感编号，先生给我。", [], ""),          # 要料号 → 拉回
        ("", [{"id": "s1", "name": "sch_layout", "input": {}}], ""),
        ("卡点：缺电容编号。", [], ""),                                  # 又停 → 拉回
        ("", [{"id": "p1", "name": "pcb_route", "input": {}}], ""),
        ("完成：工程已建，sch_audit 全 0，BOM/Gerber 已导出。", [], ""),  # 真正做完
    ]
    text, trace, calls = _run(
        "用户消息：帮我设计一个24V转5V的DCDC模块", responses, max_steps=20)
    assert calls == ["eda_invoke", "sch_layout", "pcb_route"], calls
    assert "完成" in text, text
    # 硬件长流程不是文件修改任务，不应带“未完成实际修改”尾巴
    assert "未完成实际修改" not in text, text
    print("  [OK] 硬件长流程中途停下会被推着做完")


def test_hardware_unresolved_audit_nudged_until_clean():
    queue = [
        ("", [{"id": "a1", "name": "sch_layout", "input": {}}], ""),
        ("完成：原理图排好了。", [], ""),  # 审计仍未通过 → 拉回继续修
        ("", [{"id": "a2", "name": "sch_layout", "input": {"redo": 1}}], ""),
        ("", [{"id": "p1", "name": "pcb_audit", "input": {}}], ""),
        ("完成：剩下 connector_pin_labels 没修。", [], ""),  # PCB 审计未过 → 拉回
        ("", [{"id": "p2", "name": "pcb_label_pins", "input": {}}], ""),
        ("", [{"id": "p3", "name": "pcb_audit", "input": {}}], ""),
        ("完成：原理图和 PCB 审计全部通过。", [], ""),
    ]
    ctx = {"sch": 0, "pcb": 0}
    calls_seen = []

    def fake_execute(name, tool_input):
        calls_seen.append(name)
        if name == "sch_layout":
            ctx["sch"] += 1
            if ctx["sch"] == 1:
                return {"ok": True, "check": {"counts": {"wire_overlap": 3, "text_on_wire": 1}}}
            return {"ok": True, "check": {"counts": {"wire_overlap": 0, "text_on_wire": 0}}}
        if name == "pcb_audit":
            ctx["pcb"] += 1
            if ctx["pcb"] == 1:
                return {"ok": True, "rules": [{"rule": "connector_pin_labels", "ok": False}]}
            return {"ok": True, "rules": [{"rule": "connector_pin_labels", "ok": True}]}
        return {"ok": True}

    responses = list(queue)
    seen_msgs = []

    def fake_llm(cfg_, system_prompt, messages, tools, requires_vision=False, **kwargs):
        seen_msgs.append(messages[-1]["content"] if messages else "")
        if not responses:
            return "没有更多脚本", [], ""
        return responses.pop(0)

    original_llm = cx.call_llm_with_tools
    cx.call_llm_with_tools = fake_llm
    try:
        text, trace = cx.run_tool_loop(
            {"tool_loop": {"hardware_max_tool_calls": 100}},
            "system", "用户消息：帮我设计一个555方波脉冲发生器电路板", [{"name": "dummy"}],
            fake_execute, max_steps=20,
        )
    finally:
        cx.call_llm_with_tools = original_llm
    assert calls_seen == ["sch_layout", "sch_layout", "pcb_audit", "pcb_label_pins", "pcb_audit"], calls_seen
    nudge_texts = [m for m in seen_msgs if "审计还有未通过" in str(m)]
    assert any("wire_overlap=3" in t for t in nudge_texts), nudge_texts
    assert any("connector_pin_labels" in t for t in nudge_texts), nudge_texts
    assert any("可固化方法" in t for t in nudge_texts), nudge_texts
    assert "全部通过" in text, text
    print("  [OK] 审计未通过时不允许收尾，拉回继续修")


def test_hardware_spec_question_not_nudged():
    responses = [("5V 侧要多少安？隔离吗？", [], "")]
    text, trace, calls = _run(
        "用户消息：帮我设计一个24V转5V的DCDC模块", responses)
    assert not calls, calls
    assert text == "5V 侧要多少安？隔离吗？", text
    print("  [OK] 首个需求澄清不被当成中途停顿")


def test_hardware_budget_extends_automatically():
    responses = [
        ("", [{"id": "a1", "name": "sch_read", "input": {"n": 1}}], ""),
        ("", [{"id": "a2", "name": "sch_read", "input": {"n": 2}}], ""),
        ("", [{"id": "a3", "name": "sch_read", "input": {"n": 3}}], ""),
        ("", [{"id": "a4", "name": "sch_read", "input": {"n": 4}}], ""),
        ("完成：原理图放件和连线都做完了。", [], ""),
    ]
    text, trace, calls = _run(
        "用户消息：帮我设计一个5V转3.3V的LDO电源模块原理图",
        responses,
        cfg={"tool_loop": {"hardware_max_tool_calls": 2, "hardware_max_steps": 4,
                           "hardware_continuations": 1}},
        max_steps=4,
    )
    # 第一段只给 2 次调用，续期后再给一段，4 次都应执行完，不能在第 2 次就收尾
    assert len(calls) == 4, calls
    assert "完成" in text, text
    print("  [OK] 硬件流程额度用尽会自动续期")


def test_repeated_tool_failure_forces_strategy_change():
    calls_seen = []

    def failing_execute(name, tool_input):
        calls_seen.append(name)
        return {"ok": False, "error": "DOCUMENT_NOT_ACTIVE: 请先激活文档"}

    # 10 次尝试，参数各不相同，避免触发“完全相同调用”守卫，只剩“连续失败”守卫
    queue = [
        ("", [{"id": f"c{i}", "name": "eda_invoke", "input": {"i": i}}], "")
        for i in range(10)
    ]

    def fake_llm(cfg_, system_prompt, messages, tools, requires_vision=False, **kwargs):
        if not queue:
            return "结束", [], ""
        return queue.pop(0)

    original = cx.call_llm_with_tools
    cx.call_llm_with_tools = fake_llm
    try:
        text, trace = cx.run_tool_loop(
            {}, "system", "用户消息：继续", [{"name": "dummy"}],
            failing_execute, max_steps=20)
    finally:
        cx.call_llm_with_tools = original

    # 前 6 次真正执行，之后被“连续失败”守卫暂停，不再交给执行器
    assert calls_seen == ["eda_invoke"] * 6, calls_seen
    assert any("已暂停" in str((r["result"] or {}).get("error", "")) for r in trace), \
        "同一工具连续失败应触发暂停"
    print("  [OK] 同一工具连续失败会被强制换策略并暂停")


def test_empty_response_is_retried_then_falls_back():
    # 模型返回空文本 + 无工具调用时不能当最终回答直接结束
    responses = [("", [], "")] * 8
    text, trace, calls = _run("用户消息：把 PCB 重新布局", responses)
    assert not calls
    assert text.strip(), "空回答必须有兜底文案"
    assert "没有返回最终回答" in text, text
    print("  [OK] 连续空响应有兜底文案")

    # 空一次后重试能恢复
    responses = [("", [], ""), ("布局已调整完。", [], "")]
    text, trace, calls = _run("用户消息：把 PCB 重新布局", responses)
    assert text == "布局已调整完。", text
    print("  [OK] 空响应后重试可恢复")


def test_call_llm_with_tools_fails_over_on_empty():
    backends = [{"name": "a", "type": "anthropic", "model": "m1"},
                {"name": "b", "type": "anthropic", "model": "m2"}]
    replies = iter([("", [], ""), ("好的", [{"id": "1", "name": "x", "input": {}}], "")])
    seen = []

    class FakeMeter:
        def set_backend_hint(self, *a, **k):
            pass

        def record(self, **k):
            seen.append((k.get("backend"), k.get("ok"), k.get("error")))

    orig = (cx._select_call_backends, cx._call_anthropic_tools, cx._meter)
    cx._select_call_backends = lambda *a, **k: backends
    cx._call_anthropic_tools = lambda backend, system_prompt, msgs, tools: next(replies)
    cx._meter = FakeMeter()
    try:
        text, calls, error = cx.call_llm_with_tools({}, "sys", [], [{"name": "x"}])
    finally:
        cx._select_call_backends, cx._call_anthropic_tools, cx._meter = orig
    assert error == "" and text == "好的" and calls, (text, calls, error)
    assert seen[0][0] == "a" and seen[0][1] is False, seen
    assert seen[1][0] == "b" and seen[1][1] is True, seen
    print("  [OK] 空响应视为失败并切换后端")


def main() -> int:
    tests = [fn for name, fn in sorted(globals().items()) if name.startswith("test_")]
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
