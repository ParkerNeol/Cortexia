#!/usr/bin/env python3
"""test_quality_watchdog.py — 质量指标看门狗（死结检测）

DRC 违规数 / 未连通网络数连续不改善时，即使工具每次都“成功”也要判定原地打转，
在阈值内强制中止，而不是一路跑到 max_steps。
"""

import importlib.util
import sys
from pathlib import Path

VAULT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(VAULT_DIR))


def _load_cx():
    spec = importlib.util.spec_from_file_location(
        "cx_quality_test", str(VAULT_DIR / "cortexia-ai.py"))
    cx = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cx)
    return cx


def _run(responses, execute_fn, **kwargs):
    cx = _load_cx()
    queue = list(responses)

    def fake_llm(cfg_, system_prompt, messages, tools, **kw):
        return queue.pop(0) if queue else ("结束", [], "")

    original = cx.call_llm_with_tools
    cx.call_llm_with_tools = fake_llm
    try:
        return cx.run_tool_loop(
            {}, "system", "跑一下这个任务", [{"name": "dummy"}], execute_fn,
            max_steps=kwargs.get("max_steps", 30),
            max_tool_calls=kwargs.get("max_tool_calls", 40))
    finally:
        cx.call_llm_with_tools = original


def test_drc_deadlock_aborts_early():
    # 先写一次真实文件（write_done=True），之后 DRC 一直是 307 不改善
    responses = [("写文件", [{"id": "c0", "name": "write_file",
                            "input": {"path": "out.txt", "content": "x"}}], "")]
    for i in range(30):
        responses.append(("查DRC", [{"id": f"c{i+1}", "name": "pcb_check_drc",
                                    "input": {"net": f"n{i}"}}], ""))

    def fake_execute(name, tool_input):
        if name == "write_file":
            return {"ok": True}
        return {"ok": True, "_meta": {
            "status": "success",
            "evidence": [{"kind": "drc", "ok": False, "data": {"count": 307}}]}}

    text, trace = _run(responses, fake_execute, max_steps=30, max_tool_calls=40)
    # 不应该跑满 30 步；写 1 次 + DRC 若干次后应被质量看门狗中止
    assert len(trace) < 15, len(trace)
    print(f"  [OK] DRC 无改善提前中止（trace={len(trace)} 步，未跑满 30）")


def test_drc_improving_does_not_abort():
    responses = [("写文件", [{"id": "c0", "name": "write_file",
                            "input": {"path": "out.txt", "content": "x"}}], "")]
    # DRC 逐步下降到 0，然后模型收尾
    for i, c in enumerate([300, 200, 120, 60, 20, 0]):
        responses.append((f"查DRC{c}", [{"id": f"c{i+1}", "name": "pcb_check_drc",
                                        "input": {"net": f"n{i}"}}], ""))
    responses.append(("完成了", [], ""))

    counts = iter([300, 200, 120, 60, 20, 0])

    def fake_execute(name, tool_input):
        if name == "write_file":
            return {"ok": True}
        c = next(counts)
        return {"ok": True, "_meta": {
            "status": "success",
            "evidence": [{"kind": "drc", "ok": c == 0, "data": {"count": c}}]}}

    text, trace = _run(responses, fake_execute, max_steps=30, max_tool_calls=40)
    assert len(trace) == 7, len(trace)  # 1 写 + 6 查，没有被提前中止
    print("  [OK] DRC 逐步改善不被误判为死结")


def test_quality_signal_extraction():
    cx = _load_cx()
    assert cx._quality_signal(
        "pcb_check_drc",
        {"_meta": {"evidence": [{"kind": "drc", "data": {"count": 307}}]}}
    ) == ("pcb_drc", 307.0)
    assert cx._quality_signal("pcb_route", {"failed_nets": ["A", "B"]}) == (
        "pcb_failed_nets", 2.0)
    assert cx._quality_signal("read_file", {"count": 5}) is None
    print("  [OK] 质量指标抽取正确")


def test_router_playbook_nudged():
    """布线反复失败（failed_nets 不降）时，注入专用排查手册：读 failures[].reason、
    读 cortexia_pcb_router.py 实现、禁止同参重跑——而不是把布线器当黑盒一直重跑。"""
    cx = _load_cx()
    responses = [("写文件", [{"id": "c0", "name": "write_file",
                            "input": {"path": "out.txt", "content": "x"}}], "")]
    for i in range(20):
        responses.append((f"布{i}", [{"id": f"c{i+1}", "name": "pcb_route",
                                     "input": {"pass_no": i}}], ""))
    seen = []

    def fake_llm(cfg_, system_prompt, messages, tools, **kw):
        for m in messages:
            if m.get("role") == "user":
                c = str(m.get("content"))
                if c not in seen:
                    seen.append(c)
        return responses.pop(0) if responses else ("结束", [], "")

    def fake_execute(name, tool_input):
        if name == "write_file":
            return {"ok": True}
        return {"ok": True, "failed_nets": ["PA9", "PB2"],
                "_meta": {"status": "partial", "undo": {"token": "s"}}}

    original = cx.call_llm_with_tools
    cx.call_llm_with_tools = fake_llm
    try:
        cx.run_tool_loop({}, "system", "继续改板子布线到能用", [{"name": "dummy"}],
                         fake_execute, max_steps=30, max_tool_calls=40)
    finally:
        cx.call_llm_with_tools = original
    blob = "\n".join(seen)
    assert "failures[].reason" in blob, blob
    assert "cortexia_pcb_router.py" in blob, blob
    assert "禁止用完全相同的参数再跑一次" in blob, blob
    print("  [OK] 布线卡住注入专用排查手册（读 failures/读实现/禁止同参重跑）")


if __name__ == "__main__":
    tests = [
        test_quality_signal_extraction,
        test_drc_deadlock_aborts_early,
        test_drc_improving_does_not_abort,
        test_router_playbook_nudged,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  [FAIL] {fn.__name__}: {type(exc).__name__}: {exc}")
    print("全部测试通过 [OK]" if not failed else f"{failed} 个失败")
    sys.exit(1 if failed else 0)
